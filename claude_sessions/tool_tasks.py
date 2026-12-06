"""托管命令的实时输出：跟着命令行写的任务输出文件读末尾。

命令行（stream-json 模式）开始执行一条命令时在 stdout 发 ``system/task_started``
（带 ``task_id`` 与 ``tool_use_id``，比工具调用晚两三秒），执行期间没有任何输出帧，
但输出实时写进 ``<临时目录>/claude/<项目哈希>/<会话 id>/tasks/<task_id>.output``；
结束时发 ``system/task_notification``（后台任务另有 ``task_updated``，它的终态不一定
伴随 notification），前台命令的输出文件随后被清掉。项目哈希目录的算法不明，按会话 id
找即可。

``ToolTaskTracker`` 每个托管进程一个：登记任务后由一个跟读线程每 ``interval`` 秒
轮询，只读新增的字节、每个任务只保留末尾 ``TAIL_CHARS`` 字符，文本变化时以 transient
事件 ``tool_output`` 发出**累计末尾**而不是增量——两路 SSE 重复投递、迟到事件都幂等。
``snapshot()`` 给出登记中任务的公开状态，供会话快照与详情接口兜底（中途打开页面、
SSE 断开时靠轮询）。

锁约定：一把 ``threading.Lock`` 保护 ``tasks``、输出目录缓存与跟读线程；读文件与改
记录都在锁内，``emit`` 一律在锁外调用（tracker 持锁期间不再拿别的锁）。
"""
import codecs
import glob
import os
import re
import tempfile
import threading
import time
from pathlib import Path

TAIL_CHARS = 8192          # 每个任务只保留末尾这么多字符
TICK_BYTES = 1 << 20       # 一次轮询每个任务最多读这么多字节，落后更多就跳到文件末尾
LOCATE_SECONDS = 10.0      # 输出文件这么多秒内还没出现就不再找（结束时照常收尾）
MAX_TASKS = 16             # 同时跟踪的任务上限，超出的不登记
# task_updated 的这些状态说明任务仍在执行，忽略；其余（killed/stopped/completed…）按结束收尾
RUNNING_STATES = ("running", "pending", "starting", "queued")

# CSI 序列（颜色、光标）与 OSC 序列（窗口标题等）
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# 末尾可能是还没写完的转义序列：先不发出，等后续字节到齐再判定，网页才不会卡在半截转义上
ANSI_PARTIAL_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?)?$")
# 超过这个长度的“半截转义”多半是二进制数据，不再扣着
_ANSI_HOLD_MAX = 256


def tasks_root():
    """命令行存放任务输出文件的根目录：<CLAUDE_CODE_TMPDIR 或系统临时目录>/claude。"""
    base = os.environ.get("CLAUDE_CODE_TMPDIR") or tempfile.gettempdir()
    return Path(base) / "claude"


def _root(path):
    return Path(path) if path is not None else tasks_root()


def _plain_id(value):
    """task_id / 会话 id 会拼进 glob 模式与路径：只接受不含路径分隔符的可打印非空字符串。"""
    return (isinstance(value, str) and bool(value) and value.isprintable()
            and "/" not in value and "\\" not in value)


def _new_decoder(encoding, errors="strict"):
    return codecs.getincrementaldecoder(encoding)(errors)


class ToolTaskTracker:
    """每个托管进程一个：登记正在执行的命令，跟读它们的输出文件。

    emit(data) 收到的是 ``tool_output`` 的 data（不含 hosted 字段，由 Hosted 包一层）。
    sid 可以是会话 id 字符串，也可以是返回它的函数（会话 id 在 init 前后、/clear 之后
    会变）。threaded=False 时不启动线程，由调用方直接 poll()；线程在第一次 start()
    时才起，没有在跟踪的任务时退出。
    """

    def __init__(self, emit, sid, tasks_root=None, interval=0.5, emit_interval=0.5,
                 threaded=True):
        self.emit = emit
        self.sid = sid
        self.root = _root(tasks_root)
        self.interval = interval            # 跟读线程的轮询间隔（秒），线程每轮读取
        self.emit_interval = emit_interval  # 同一任务两次事件的最小间隔（秒）
        self.threaded = threaded
        self.tasks = {}                     # task_id -> 记录（按登记顺序）
        self._closing = []                  # 已移出 tasks、结束事件还没送达的记录（只供 count）
        self.lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread = None
        self.tasks_dir = None               # 定位成功的输出目录缓存，连同它所属的会话 id
        self.tasks_dir_sid = None

    def _session_id(self):
        return self.sid() if callable(self.sid) else self.sid

    # ---------- 登记 / 收尾 ----------

    def start(self, task_id, tool_use_id, job_id, name="", input_data=None,
              description="", background=False):
        """登记一条开始执行的命令；重复的 task_id、超过上限或已停止时忽略。"""
        with self.lock:
            if (self._stopped.is_set() or not _plain_id(task_id)
                    or task_id in self.tasks or len(self.tasks) >= MAX_TASKS):
                return
            self.tasks[task_id] = {
                "task_id": task_id, "tool_use_id": tool_use_id, "job": job_id,
                "name": name if isinstance(name, str) else "",
                "input": dict(input_data) if isinstance(input_data, dict) else {},
                "description": description if isinstance(description, str) else "",
                "background": bool(background),
                "started_mono": time.monotonic(), "gave_up": False,
                "offset": 0, "text": "", "esc": "", "bytes": 0, "lines": 0,
                "encoding": "utf-8", "decoder": _new_decoder("utf-8"), "errors": "strict",
                "sent": "", "last_emit": None,
            }
            self._ensure_thread_locked()

    def finish(self, task_id, status="completed"):
        """任务结束：补读一次，发 done 事件并移除；返回这个任务此前是否在跟踪中。

        结束不受节流限制；输出文件已经被清掉时带着已读到的末尾收尾，不清空文本。
        记录一进来就移出 tasks（快照、轮询与重复的结束帧都看不到它），但结束事件送达
        之前仍计入 count()：看到 tool_output 的调用方随后查数量，两者要对得上。
        """
        with self.lock:
            rec = self.tasks.pop(task_id, None)
            if rec is None:
                return False
            self._advance_locked(rec, final=True)
            self._flush_locked(rec)
            event = self._event(rec, done=True,
                                status=status if isinstance(status, str) and status
                                else "completed")
            self._closing.append(rec)
        try:
            self.emit(event)
        finally:
            with self.lock:
                self._closing = [item for item in self._closing if item is not rec]
        return True

    def note_status(self, task_id, status):
        """task_updated 的 patch.status：仍在执行的状态忽略，其余按 finish 收尾。"""
        if isinstance(status, str) and status not in RUNNING_STATES:
            return self.finish(task_id, status)
        return False

    def drop_job(self, job_id):
        """回合结束：这个 job 还在跟踪的任务直接丢，不发事件。"""
        with self.lock:
            for task_id in [tid for tid, rec in self.tasks.items() if rec["job"] == job_id]:
                del self.tasks[task_id]

    def snapshot(self):
        """登记中任务的公开状态（字段同事件，done 恒为 False）。"""
        with self.lock:
            return [self._event(rec) for rec in self.tasks.values()]

    def count(self):
        """在跟踪的任务数，含结束事件正在送达的那几个。"""
        with self.lock:
            return len(self.tasks) + len(self._closing)

    def stop(self):
        """进程退出：让跟读线程退出并清掉记录；之后的 start() 直接忽略。"""
        with self.lock:
            self._stopped.set()
            self.tasks.clear()
            self._closing = []
            self.tasks_dir = self.tasks_dir_sid = None
            self._thread = None

    # ---------- 轮询 ----------

    def poll(self):
        """轮询一遍：读每个任务新增的字节，文本有变化的按节流发事件。"""
        events = []
        with self.lock:
            now = time.monotonic()
            for rec in list(self.tasks.values()):
                self._advance_locked(rec)
                if (rec["text"] and rec["text"] != rec["sent"]
                        and (rec["last_emit"] is None
                             or now - rec["last_emit"] >= self.emit_interval)):
                    rec["sent"], rec["last_emit"] = rec["text"], now
                    events.append(self._event(rec))
        for event in events:
            self.emit(event)

    def _run(self):
        try:
            while not self._stopped.wait(self.interval):
                try:
                    self.poll()
                except Exception as e:      # 跟读线程不能因为一次读失败就死掉
                    print(f"[tool-tasks] 轮询输出文件失败: {e}", flush=True)
                with self.lock:
                    if not self.tasks:
                        self._thread = None     # 没有在跟踪的任务：线程退出，下次 start 再起
                        return
        finally:
            with self.lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _ensure_thread_locked(self):
        if not self.threaded or self._thread is not None or self._stopped.is_set():
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"tool-tasks-{id(self):x}")
        self._thread.start()

    # ---------- 读文件（以下都在锁内） ----------

    def _locate_locked(self, rec):
        """输出文件路径；还没出现（或已放弃寻找）时返回 None。"""
        sid = self._session_id()
        if not _plain_id(sid):
            return None
        if (self.tasks_dir is not None
                and (self.tasks_dir_sid != sid or not self.tasks_dir.is_dir())):
            self.tasks_dir = None           # 会话目录被挪走，或换了会话（/clear）：重新定位
        if self.tasks_dir is not None:
            return self.tasks_dir / f"{rec['task_id']}.output"
        if rec["gave_up"]:
            return None
        if time.monotonic() - rec["started_mono"] > LOCATE_SECONDS:
            rec["gave_up"] = True
            return None
        pattern = f"*/{glob.escape(sid)}/tasks/{glob.escape(rec['task_id'])}.output"
        try:
            match = next(iter(self.root.glob(pattern)), None)
        except OSError:
            match = None
        if match is None:
            return None
        self.tasks_dir, self.tasks_dir_sid = match.parent, sid
        return match

    def _advance_locked(self, rec, final=False):
        """读输出文件新增的字节并累计到记录上。

        final 为真是结束前的补读：文件没了或变短，就带着已读到的末尾收尾（只增不减）。
        """
        path = self._locate_locked(rec)
        if path is None:
            return
        try:
            size = os.stat(path).st_size
        except OSError:
            return                          # 文件刚好被删或被独占打开：这次不读
        if size < rec["offset"]:
            if final:
                return
            self._reset_reader(rec)         # 文件被清空重写：从头读
        start = rec["offset"]
        skipped = False
        if size - start > TICK_BYTES:
            start = size - TICK_BYTES       # 落后太多（一次读不完）：跳到末尾只读最后一段
            skipped = True
        if skipped:
            # 解码器里没解完的半个字符、扣着的半截转义序列都属于被跳过的那一段：带着它们解
            # 新读到的字节会出错（UTF-8 的续字节被当成 GBK，满屏乱码）。换一个同编码、
            # 同出错模式的新解码器，已判定的编码与 replace 模式都保留
            rec["decoder"] = _new_decoder(rec["encoding"], errors=rec["errors"])
            rec["esc"] = ""
        try:
            with open(path, "rb") as stream:
                stream.seek(start)
                raw = stream.read(size - start)
        except OSError:
            return
        if not raw:
            return
        rec["offset"] = start + len(raw)
        data = raw
        if skipped:
            # 从文件中间读起会切在多字节字符上（UTF-8 的续字节当 GBK 解就是满屏乱码）：
            # 丢掉开头不完整的一行。换行不会出现在 UTF-8 / GBK 的多字节字符里，行首一定是字符边界
            nl = raw.find(b"\n")
            data = raw[nl + 1:] if nl >= 0 else raw
        if not data:
            return
        rec["bytes"] += len(data)
        text = self._decode_locked(rec, data)
        if text is None:
            # 换了编码：从头重读一遍（记录已归零，不会再触发换编码；仍解不出按 replace 解）
            self._reset_reader(rec)
            self._advance_locked(rec, final)
            return
        self._append_locked(rec, text)

    @staticmethod
    def _reset_reader(rec):
        rec.update(offset=0, text="", esc="", bytes=0, lines=0,
                   decoder=_new_decoder(rec["encoding"]), errors="strict")

    def _decode_locked(self, rec, data):
        """把新读到的字节交给任务的解码器，返回解出的文本；要求调用方换编码重读时返回 None。

        末尾不完整的多字节字符由增量解码器留在缓冲里，等下一片到齐再解（跨读取切开的
        UTF-8 不会解出替换字符）。先按 UTF-8 严格解；中文 Windows 上 PowerShell 的输出常是
        GBK，如果到出错位置为止解出的全是 ASCII（两种编码逐字节相同，重读不丢东西），
        就改用 gb18030 从头重读；已经解出过非 ASCII 的说明输出确实是 UTF-8（或混了编码），
        之后的非法字节用替换字符解，不让线程崩掉。
        """
        decoder = rec["decoder"]
        try:
            return decoder.decode(data)
        except UnicodeDecodeError as e:
            # 出错位置之前的字节都已严格解出。e.object 是解码器实际拿到的整段
            # （含上一片末尾没解完的尾巴），所以前缀要按它的下标切
            valid_prefix = bytes(e.object or b"")[:e.start]
        if (rec["encoding"] == "utf-8" and rec["text"].isascii()
                and valid_prefix.isascii()):
            rec["encoding"] = "gb18030"
            return None
        # 出错后解码器还留着上一片末尾没解完的字节：一并交给新的解码器
        pending, _ = decoder.getstate()
        rec["errors"] = "replace"
        rec["decoder"] = decoder = _new_decoder(rec["encoding"], errors="replace")
        return decoder.decode(pending + data)

    @staticmethod
    def _append_locked(rec, text):
        """把解出的文本并进累计末尾：去转义序列、数行数、裁到 TAIL_CHARS。"""
        text = ANSI_RE.sub("", rec["esc"] + text)
        rec["esc"] = ""
        tail = ANSI_PARTIAL_RE.search(text)
        if tail and len(text) - tail.start() <= _ANSI_HOLD_MAX:
            rec["esc"], text = text[tail.start():], text[:tail.start()]
        rec["text"] = (rec["text"] + text)[-TAIL_CHARS:]
        rec["lines"] += text.count("\n")

    def _flush_locked(self, rec):
        """结束：把转义缓冲与解码器里没解完的尾巴按替换字符补进文本。"""
        pending, _ = rec["decoder"].getstate()
        leftover = rec["esc"] + pending.decode(rec["encoding"], errors="replace")
        rec["esc"] = ""
        if leftover:
            rec["text"] = (rec["text"] + leftover)[-TAIL_CHARS:]
            rec["lines"] += leftover.count("\n")

    @staticmethod
    def _event(rec, done=False, status=""):
        return {"job": rec["job"], "tool_use_id": rec["tool_use_id"],
                "task_id": rec["task_id"], "name": rec["name"],
                "input": dict(rec["input"]), "description": rec["description"],
                "background": rec["background"], "text": rec["text"],
                "bytes": rec["bytes"], "lines": rec["lines"],
                "done": done, "status": status}
