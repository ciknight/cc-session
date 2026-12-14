"""脱敏的严格进程证据。缺席不是退出；不使用看板的宽松存活判定。"""
import ctypes
import errno
import json
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

_WINDOWS_EPOCH_NS = 11_644_473_600 * 10**9
_MAX_REGISTRATION_BYTES = 64 * 1024


@lru_cache(maxsize=None)
def _win_api(name, result, *args):
    fn = getattr(ctypes.WinDLL("kernel32", use_last_error=True), name)
    fn.restype = result
    fn.argtypes = args
    return fn


def _open_windows(pid):
    from ctypes import wintypes as w

    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE；不请求结束进程的权限。
    handle = _win_api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)(
        0x1000 | 0x100000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _close_windows(handle):
    from ctypes import wintypes as w

    _win_api("CloseHandle", w.BOOL, w.HANDLE)(handle)


def _creation_windows(handle):
    from ctypes import wintypes as w

    ptr = ctypes.POINTER(w.FILETIME)
    dates = [w.FILETIME() for _ in range(4)]
    if not _win_api("GetProcessTimes", w.BOOL, w.HANDLE, ptr, ptr, ptr, ptr)(
            handle, *(ctypes.byref(date) for date in dates)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (dates[0].dwHighDateTime << 32) | dates[0].dwLowDateTime


def _wait_windows(handle):
    from ctypes import wintypes as w

    result = _win_api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)(handle, 0)
    if result == 0:              # WAIT_OBJECT_0
        return "exited"
    if result == 0x102:          # WAIT_TIMEOUT
        return "alive"
    return "unknown"


def _windows_parent_map():
    """系统快照中的原始 PPID，不因父已退出而漏掉其仍存活的直系后代。"""
    from ctypes import wintypes as w

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("pid", w.DWORD),
            ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
            ("ppid", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
            ("exe", w.WCHAR * 260),
        ]

    # 快照后再打开 PID。创建时间若晚于这个下界，无法确认打开的是快照中的实例。
    started_by = (time.time_ns() + _WINDOWS_EPOCH_NS) // 100
    snapshot = _win_api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)(2, 0)
    if snapshot == ctypes.c_void_p(-1).value or not snapshot:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # 局部结构的指针经 void* 传给 Win32。
        first = _win_api("Process32FirstW", w.BOOL, w.HANDLE, ctypes.c_void_p)
        next_entry = _win_api("Process32NextW", w.BOOL, w.HANDLE, ctypes.c_void_p)
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        by_parent = {}
        if not first(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if entry.pid:
                by_parent.setdefault(entry.ppid, []).append(entry.pid)
            if not next_entry(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() != 18:    # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(ctypes.get_last_error())
                return started_by, by_parent
    finally:
        _close_windows(snapshot)


class WriterProcess:
    """已核实的进程实例。实例句柄一直保留，绝不按 PID 重新等待。"""

    def __init__(self, identity, handle=None, proc=None):
        self.identity = identity
        self._handle = handle
        self._proc = proc

    def state(self) -> str:
        try:
            if self._proc is not None:
                return "alive" if self._proc.poll() is None else "exited"
            if self._handle is not None:
                return _wait_windows(self._handle)
        except OSError:
            pass
        return "unknown"

    def close(self) -> None:
        handle, self._handle = self._handle, None
        self._proc = None   # Popen 拥有自己的句柄，不在这里关闭它的句柄或结束进程。
        if handle is not None:
            _close_windows(handle)


def hosted_writer(proc) -> Optional[WriterProcess]:
    """调用方确认 SID；只认曾以 Popen.poll() 观察到仍存活的对应实例。"""
    try:
        if proc.poll() is not None:
            return None
        if os.name == "nt":
            # 直接取 Popen 句柄的创建时间，避免先 poll 后从已复用的 PID 取到别的进程。
            created = _creation_windows(int(proc._handle))
        else:
            import psutil
            try:
                created = psutil.Process(proc.pid).create_time()
            except psutil.Error:
                return None
        if proc.poll() is None:
            return WriterProcess((proc.pid, created), proc=proc)
    except (OSError, AttributeError, ImportError):
        pass
    return None


@dataclass(frozen=True)
class WriterProbe:
    reliable: bool
    processes: tuple[WriterProcess, ...] = ()
    _exited: tuple[tuple[int, int], ...] = field(default=(), repr=False)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        for proc in self.processes:
            proc.close()


def _record_create_matches(expected, actual):
    if type(expected) is str and expected.isascii() and expected.isdecimal() and len(expected) <= 20:
        return int(expected) == actual
    # JS Number 的 FILETIME 最低位可能已舍入；只接受同一浮点值，不用秒级容差。
    return type(expected) is int and 0 < expected < 2**64 and float(expected) == float(actual)


def _registered_process(path, record):
    pid = record.get("pid")
    if (os.name != "nt" or type(pid) is not int or not 0 < pid < 2**32
            or path.name.lower() != f"{pid}.json"):
        raise ValueError
    handle = _open_windows(pid)
    try:
        created = _creation_windows(handle)
        if not _record_create_matches(record.get("procStart"), created):
            raise ValueError
        state = _wait_windows(handle)
        if state == "alive":
            process = WriterProcess((pid, created), handle=handle)
            handle = None
            return process
        if state != "exited":
            raise ValueError
        # 已退出的可核实但不是新观察到的活进程；仅用身份排除未观察到的接管。
        return (pid, created)
    finally:
        if handle is not None:
            _close_windows(handle)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def probe_registered_writers(claude_dir: Path, sid: str) -> WriterProbe:
    """读指定配置的登记。无目录与扫描失败不同；调用方负责关闭返回的句柄。"""
    root = Path(claude_dir) / "sessions"
    processes = []
    exited = []
    reliable = True
    try:
        with os.scandir(root) as entries:
            paths = [Path(entry.path) for entry in entries if entry.name.lower().endswith(".json")]
    except FileNotFoundError as exc:
        # Windows 失联目录/无效盘符等不等价于普通的文件或路径不存在。
        if getattr(exc, "winerror", None) not in (None, 2, 3) or exc.errno != errno.ENOENT:
            return WriterProbe(False)
        return WriterProbe(True)
    except OSError:
        return WriterProbe(False)
    for path in paths:
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError
            with path.open("rb") as stream:
                data = stream.read(_MAX_REGISTRATION_BYTES + 1)
            if len(data) > _MAX_REGISTRATION_BYTES:
                raise ValueError
            record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(record, dict) or not isinstance(record.get("sessionId"), str) or not record["sessionId"]:
                raise ValueError
            if record["sessionId"] == sid:
                proc = _registered_process(path, record)
                if isinstance(proc, WriterProcess):
                    processes.append(proc)
                else:
                    exited.append(proc)
        except (OSError, ValueError, RecursionError):
            # 读不到 SID 的条目可能恰好属于目标；不能当成目标没有写入者。
            reliable = False
    return WriterProbe(reliable, tuple(processes), tuple(exited))


class ExitEvidence:
    """按 SID 留存已观察到的写入者和后代；退出后仍留句柄，直到调用方丢弃证据。"""

    def __init__(self):
        self._writers = {}       # sid -> {(pid, 创建时间): WriterProcess}
        self._blocked = set()
        self._lock = threading.Lock()

    def _remember(self, sid, process):
        writers = self._writers.setdefault(sid, {})
        existing = writers.get(process.identity)
        if existing is process:
            return
        if existing is None or process._proc is not None and existing._proc is None:
            writers[process.identity] = process
            if existing is not None:
                existing.close()
        else:
            process.close()

    def observe(self, sid: str, process: WriterProcess) -> None:
        """接收已确认关联的写入者并接管句柄；此时也尝试跟踪其后代。"""
        with self._lock:
            self._remember(sid, process)
            self._state(sid)

    def block(self, sid: str) -> None:
        """已知可能有额外写入者，但无法绑定进程实例；本批不允许自动写。"""
        with self._lock:
            self._blocked.add(sid)

    def _sample_descendants(self, writers):
        started_by, by_parent = _windows_parent_map()
        todo = list(writers)
        known_pids = {pid for pid, _ in todo}
        while todo:
            parent_pid, parent_created = todo.pop()
            for pid in by_parent.get(parent_pid, ()):
                if pid in known_pids:
                    continue
                handle = _open_windows(pid)
                try:
                    created = _creation_windows(handle)
                    if created < parent_created:
                        continue   # 较老的另一实例不是这个父进程创建的。
                    if created > started_by or _wait_windows(handle) != "alive":
                        # 快照后启动、消失、或等待失败，均不能核实活的子进程实例。
                        raise ValueError
                    process = WriterProcess((pid, created), handle=handle)
                    writers[process.identity] = process
                    handle = None
                    known_pids.add(pid)
                    todo.append(process.identity)
                finally:
                    if handle is not None:
                        _close_windows(handle)

    def _state(self, sid):
        writers = self._writers.get(sid)
        if not writers:
            return "unknown"
        # 先查退出，再取一份树快照；不以某进程还活着时取得的旧快照证明其退出后没有孩子。
        before = {p.state() for p in writers.values()}
        if os.name == "nt" and sid not in self._blocked:
            try:
                self._sample_descendants(writers)
            except (OSError, ValueError):
                self._blocked.add(sid)
        after = {p.state() for p in writers.values()}
        if "alive" in before or "alive" in after:
            return "alive"
        if (os.name != "nt" or sid in self._blocked
                or before != {"exited"} or after != {"exited"}):
            return "unknown"
        return "exited"

    def state(self, sid: str) -> str:
        """只复核保留的实例和后代；最终写入还须调用 sample 复查登记。"""
        with self._lock:
            return self._state(sid)

    def _collect(self, claude_dir, sid):
        probe = probe_registered_writers(claude_dir, sid)
        if not probe.reliable and sid in self._writers:
            # 证据已经建立后，出现过未能核验的登记；它消失也不代表没发生接管。
            self._blocked.add(sid)
        for proc in probe.processes:
            self._remember(sid, proc)
        writers = self._writers.get(sid, {})
        if any(identity not in writers for identity in probe._exited):
            # 换了 owner 但未见其存活及后代；登记随后消失也不能沿用老 owner 的退出。
            self._blocked.add(sid)
        return probe

    def sample(self, claude_dir: Path, sid: str) -> str:
        """捕捉新登记／接管者并复核已有证据。一次读取失败不解释为退出。"""
        with self._lock:
            probe = self._collect(claude_dir, sid)
            state = self._state(sid)
            if not probe.reliable:
                return "unknown"
            if state == "exited":
                # 进程核对期间可能出现新登记。此处仍不是写屏障，须在写入保护内再校验。
                latest = self._collect(claude_dir, sid)
                if not latest.reliable or sid in self._blocked:
                    return "unknown"
                if latest.processes:
                    return "alive"
            return state

    def discard(self, sid: str) -> None:
        with self._lock:
            for proc in self._writers.pop(sid, {}).values():
                proc.close()
            self._blocked.discard(sid)

    def close(self) -> None:
        with self._lock:
            for writers in self._writers.values():
                for proc in writers.values():
                    proc.close()
            self._writers.clear()
            self._blocked.clear()
