"""冷回填的进程池：扫描缓存缺失时，把需要整份重读的转录交给子进程并行解析。

逐行解析的时间大半在 json.loads 上，它持着 GIL，多线程没有收益，所以用进程。
子进程里跑的是与轮询线程同一套逐行解析（Monitor.handle_line），结果以扫描缓存
同样的状态形式交回主进程，由主进程当作“缓存命中”登记。

- 只有静音的历史才交给子进程：登记时整份文件都在回填与检测水位之内（文件早于
  服务启动），子进程按登记时的长度解析，之后追加的字节仍由轮询线程按实时规则处理。
- 文件身份（设备号、文件号）在派发时记下，结果交回时再核对一次；期间被替换或
  截短的，登记作废、下一轮重新登记。
- 进程池按需启动，闲置 BACKFILL_IDLE_SECONDS 后关闭；派发失败或子进程崩溃时
  调用方退回原来的逐轮解析，回填不依赖进程池。
"""
import multiprocessing
import os
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, CancelledError, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from . import config, usage, util

AUTO_WORKER_LIMIT = 8

_monitor = None            # 每个子进程一份：只用来跑 handle_line，不扫描、不启动线程


def default_workers():
    """按逻辑处理器数量取子进程数，至多 AUTO_WORKER_LIMIT 个。"""
    count = os.cpu_count() or 2
    return max(1, min(AUTO_WORKER_LIMIT, count // 2))


def _worker_init():
    """子进程启动时降低优先级：回填只占用空闲的处理器，不与用户手头的工作争抢。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")     # 控制台代码页显示不了的字符不致任务失败
        except (AttributeError, OSError, ValueError):
            pass
    try:
        if os.name == "nt":
            import psutil
            psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(5)
    except Exception:
        pass


def _worker_monitor():
    global _monitor
    if _monitor is None:
        from . import core                           # 延迟导入：core 反过来导入本模块
        # 构造时的启动提示（上次没跑完的托管回合等）由主进程负责打印，
        # 每个子进程再打一遍只会重复
        with _silenced_logs():
            _monitor = core.Monitor(600)
    return _monitor


class _silenced_logs:
    """暂时屏蔽日志输出（仅构造服务对象这一小段）。"""

    def __enter__(self):
        self._original = util.safe_log
        util.safe_log = lambda *args, **kwargs: None
        return self

    def __exit__(self, *exc):
        util.safe_log = self._original
        return False


def is_interruption(result):
    """任务结果是不是“进程池被中断”：服务关闭时取消，或子进程被结束/崩溃。

    这两种情况由进程池统一说明，调用方只退回原路径，不必逐个会话再记一行失败。
    """
    return isinstance(result, (CancelledError, BrokenProcessPool))


def parse_transcript(path, sid, parent_id, is_subagent, limit, identity):
    """子进程入口：把转录的 [0, limit) 从头解析一遍。

    返回 {offset, buf, tail, state}——与扫描缓存条目相同的几部分：已读到的位置、
    尚未完成的尾行、末尾校验样本和累计状态。文件打不开、读失败时抛出异常；
    打开的不是派发时那个文件（已被替换）时返回 None。
    """
    path = Path(path)
    mon = _worker_monitor()
    sess = mon._new_session(sid, path, parent_id, is_subagent)
    sess.replay_until = float("inf")
    sess.secret_replay_until = float("inf")
    offset = 0
    buf = b""
    tail = b""
    sample = config.SCAN_TAIL_SAMPLE_BYTES
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        if (st.st_dev, st.st_ino) != tuple(identity):
            return None
        while offset < limit:
            chunk = f.read(min(config.SCAN_MAX_BYTES_PER_TICK, limit - offset))
            if not chunk:
                break
            parsed = offset - len(buf)
            # 与轮询线程同样的切分方式：本轮只处理完整行，其余留给调用方
            *lines, buf = (buf + chunk).split(b"\n", config.SCAN_MAX_LINES_PER_TICK)
            mon._parse_lines(sess, lines, parsed)
            offset += len(chunk)
            if len(chunk) >= sample:
                tail = chunk[-sample:]
            else:
                tail = (tail + chunk)[-sample:]
    return {"offset": offset, "buf": buf, "tail": tail, "state": sess.cache_state()}


def scan_agent(path, name):
    """子进程入口：从头读完一份独立子代理转录的用量。

    返回 (落盘形式的一行, 读到的位置)；文件不存在或读失败返回 None。
    落盘形式不保存未封口消息的真实 id，之后的增量跟读会从该消息起点重读一遍。
    """
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return None
    identity = (st.st_dev, st.st_ino) if st.st_ino else None
    au = usage.AgentUsage(file_identity=identity)
    end = usage.scan_usage_lines(path, 0, au.feed, identity=identity)
    if end is None or end is usage.RECOUNT_ABORTED:
        return None
    return usage.AgentUsage.to_list({name: au})[0], end


class BackfillPool:
    """按需启动的子进程池；完成的任务由一条收集线程在主进程里交回。"""

    def __init__(self, workers=None, idle_seconds=None):
        self.max_workers = config.BACKFILL_WORKERS if workers is None else workers
        self.idle_seconds = (config.BACKFILL_IDLE_SECONDS if idle_seconds is None
                             else idle_seconds)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.pending = {}         # Future -> 回调
        self.executor = None
        self.thread = None
        self.closed = False
        self.retry_at = 0.0       # 子进程崩溃后到这个时刻之前不再派发

    def submit(self, fn, args, callback):
        """派发一个任务，完成后在收集线程里调用 callback(结果或异常)。

        返回 False 表示没有派发（已关闭、已停用、刚崩溃过或启动失败），调用方
        自行退回原路径；返回 True 之后回调一定会被调用一次。
        """
        if self.closed or self.max_workers == 0:
            return False
        with self.lock:
            if self.closed or self.max_workers == 0 or time.monotonic() < self.retry_at:
                return False
            try:
                if self.executor is None:
                    workers = self.max_workers if isinstance(self.max_workers, int) \
                        and self.max_workers > 0 else default_workers()
                    self.executor = ProcessPoolExecutor(
                        max_workers=workers,
                        mp_context=multiprocessing.get_context("spawn"),
                        initializer=_worker_init)
                future = self.executor.submit(fn, *args)
            except Exception as e:            # 启动不了子进程：退回原路径
                self._drop_executor()
                self.retry_at = time.monotonic() + config.BACKFILL_RETRY_SECONDS
                _log(f"[backfill] 子进程池不可用，改由轮询线程解析: {type(e).__name__}")
                return False
            self.pending[future] = callback
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._collect, daemon=True,
                                               name="backfill-collect")
                self.thread.start()
        self.wake.set()
        return True

    def close(self):
        """服务关闭：未开始的任务按取消交回，正在运行的子进程立即结束。"""
        with self.lock:
            self.closed = True
            executor = self.executor
            procs = self.worker_processes()
            self.executor = None
        self.wake.set()
        if executor is not None:
            # 未开始的任务按取消交回；正在解析的子进程直接结束——它们只读转录、
            # 没有需要收尾的状态，没做完的留给下次启动（有缓存的接着读）
            executor.shutdown(wait=False, cancel_futures=True)
            for proc in procs:
                try:
                    proc.terminate()
                except Exception:
                    pass

    def worker_processes(self):
        """进程池当前的子进程（multiprocessing.Process）；池没启动时为空。"""
        return list(getattr(self.executor, "_processes", {}).values()) if self.executor else []

    def _drop_executor(self):
        """收集线程专用：关掉进程池（子进程随队列关闭而退出）。"""
        executor = self.executor
        self.executor = None
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def _collect(self):
        """收集线程：把完成的任务交回调用方。

        线程无论怎样结束（闲置退出、服务关闭，或自身出错），都不会留下已派发却
        没有交回的任务：自身出错时，没交回的任务按失败通知调用方，由它们退回原路径。
        """
        failed = False
        try:
            self._collect_loop()
        except Exception as e:
            failed = True
            _log(f"[backfill] 收集线程异常退出，未完成的转录改由轮询线程解析: {type(e).__name__}")
        finally:
            if failed:
                with self.lock:
                    self._release_collector_locked()
                    remaining = dict(self.pending)
                    self.pending.clear()
                for callback in remaining.values():
                    try:
                        callback(RuntimeError("backfill collector stopped"))
                    except Exception:
                        pass

    def _release_collector_locked(self):
        """收集线程退出前调用（持有 lock）：先把自己从“当前收集线程”上摘掉。

        摘掉之后提交的任务会启动新的收集线程；不摘的话，本线程“还活着但不再
        处理任务”的最后一瞬里提交的任务就永远没人接收。
        """
        if self.thread is threading.current_thread():
            self.thread = None

    def _collect_loop(self):
        idle_since = None
        while True:
            with self.lock:
                pending = dict(self.pending)
                if not pending and self.closed:
                    self._release_collector_locked()
                    self._drop_executor()
                    return
            if not pending:
                now = time.monotonic()
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= self.idle_seconds:
                    with self.lock:
                        if self.pending:
                            idle_since = None
                            continue
                        self._release_collector_locked()
                        self._drop_executor()      # 闲置够了：关掉进程池，下次派发再启动
                        return
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            idle_since = None
            done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            broken = False
            for future in done:
                with self.lock:
                    callback = self.pending.pop(future, None)
                if callback is None:
                    continue
                try:
                    result = future.result()
                except BaseException as e:    # 含任务的异常、取消与子进程崩溃
                    result = e
                broken = broken or isinstance(result, BrokenProcessPool)
                try:
                    callback(result)
                except Exception as e:
                    _log(f"[backfill] 交回结果失败: {type(e).__name__}")
            if broken:
                with self.lock:
                    self.retry_at = time.monotonic() + config.BACKFILL_RETRY_SECONDS
                    self._drop_executor()
                _log("[backfill] 子进程异常退出，剩余转录改由轮询线程解析")


def _log(text):
    util.safe_log(text, flush=True)
