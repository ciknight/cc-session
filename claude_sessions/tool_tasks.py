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
import stat
import tempfile
import threading
import time
from pathlib import Path

from .secret_display import HIDDEN_TEXT, StreamMask, mask_clip

TAIL_CHARS = 8192          # 每个任务只保留打码后的末尾
TICK_BYTES = 1 << 20       # 一次轮询每个任务顺序追赶的字节预算（不跳读）
_BOUNDARY_BYTES = 4096     # 按打开句柄验证文件开头和已确认 offset 前的边界
LOCATE_SECONDS = 10.0      # 输出文件这么多秒内还没出现就不再找（结束时照常收尾）
MAX_TASKS = 16             # 同时跟踪的任务上限，超出的不登记
# task_updated 的这些状态说明任务仍在执行，忽略；其余（killed/stopped/completed…）按结束收尾
RUNNING_STATES = ("running", "pending", "starting", "queued")

# 识别 CSI（颜色/光标）、OSC（标题）、DCS/SOS/PM/APC 字符串及普通 ESC 转义。
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)"
                     r"|[PX^_][^\x1b]*\x1b\\|[ -/]+[0-~]|[0-OQ-WYZ\\`-~])")
ANSI_PARTIAL_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?"
                             r"|[PX^_][^\x1b]*\x1b?|[ -/]+)?\Z")
_ANSI_HOLD_MAX = 256  # 控制序列过长而仍未结束：隐藏，而不是把缓冲内容当正常文本
_BAD_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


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
        self._generation = 0

    def _session_id(self):
        return self.sid() if callable(self.sid) else self.sid

    # ---------- 登记 / 收尾 ----------

    def start(self, task_id, tool_use_id, job_id, name="", input_data=None,
              description="", background=False):
        """登记执行中的命令；input_data 是调用者已打码的白名单投影。"""
        with self.lock:
            if (self._stopped.is_set() or not _plain_id(task_id)
                    or task_id in self.tasks or len(self.tasks) >= MAX_TASKS):
                return
            self._generation += 1
            self.tasks[task_id] = {
                "task_id": task_id, "tool_use_id": tool_use_id, "job": job_id,
                "name": mask_clip(name, 120) if isinstance(name, str) else "",
                "input": dict(input_data) if isinstance(input_data, dict) else {},
                "description": mask_clip(description, 300) if isinstance(description, str) else "",
                "background": bool(background),
                "generation": self._generation, "revision": 0, "sent_revision": 0,
                "started_mono": time.monotonic(), "gave_up": False,
                # file_id / sample：按实际打开的句柄核对还是同一份文件、同一段内容
                "file_id": None, "sample": b"",
                "offset": 0, "text": "", "esc": "", "bytes": 0, "lines": 0,
                "encoding": "utf-8", "decoder": _new_decoder("utf-8"), "ascii": True,
                "mask": StreamMask(), "last_emit": None,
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
            self._advance_locked(rec)
            if rec["mask"] is not None:
                # 流结束只放出判定过的尾巴；未闭合的私钥/令牌前缀一律隐藏
                tail = rec["mask"].finish()
                if tail:
                    self._append_visible_locked(rec, tail)
            rec["revision"] += 1
            event = self._event(rec, done=True,
                                status=mask_clip(status, 80) if isinstance(status, str) and status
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
        """轮询一遍：读每个任务新增的字节，文本/状态有变化的按节流发事件。"""
        events = []
        with self.lock:
            now = time.monotonic()
            for rec in list(self.tasks.values()):
                self._advance_locked(rec)
                if (rec["revision"] > rec["sent_revision"]
                        and (rec["last_emit"] is None
                             or now - rec["last_emit"] >= self.emit_interval)):
                    rec["sent_revision"] = rec["revision"]
                    rec["last_emit"] = now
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
        """按已确认的 offset 顺序读新增字节；无法证明连续时不发布猜测的内容。

        每次读取前用实际打开的句柄核对：文件身份没变、已确认 offset 之前
        那段边界样本没被改写、文件没有变短。任一不满足就停止发布这个任务
        （保留已经打码的文本），绝不把另一次写入的内容当成续写。
        final 为真时只做同样的补读，不刷新未确认的尾巴。
        """
        if rec["mask"] is None:
            return False
        path = self._locate_locked(rec)
        if path is None:
            return False
        try:
            stream = open(path, "rb")
        except OSError:
            return False                      # 文件刚好被删或被独占打开：这次不读
        with stream:
            try:
                stat = os.fstat(stream.fileno())
            except OSError:
                return False
            identity = (stat.st_dev, stat.st_ino)
            size = stat.st_size
            if rec["file_id"] is None:
                rec["file_id"] = identity
            elif identity != rec["file_id"]:
                return self._untrusted_locked(rec)      # 同名换了一份文件
            if size < rec["offset"]:
                return self._untrusted_locked(rec)      # 变短：新内容未必是续写
            sample = rec["sample"]
            if sample:
                try:
                    stream.seek(rec["offset"] - len(sample))
                    if stream.read(len(sample)) != sample:
                        return self._untrusted_locked(rec)  # 已确认区域被改写
                except OSError:
                    return False
            if size == rec["offset"]:
                return False
            start = rec["offset"]
            try:
                raw = stream.read(min(TICK_BYTES, size - start))
            except OSError:
                return False
        if not raw:
            return False
        rec["offset"] = start + len(raw)
        rec["sample"] = (rec["sample"] + raw)[-_BOUNDARY_BYTES:]
        rec["bytes"] += len(raw)
        text = self._decode_locked(rec, raw)
        if text is None:
            # 换了编码：从头重读一遍（记录已归零，不会再触发换编码）
            self._reset_reader(rec)
            self._advance_locked(rec, final)
            return True
        rec["revision"] += 1
        self._append_locked(rec, text)
        return True

    @staticmethod
    def _untrusted_locked(rec):
        # 证据链断了：不再读这个文件，只保留已安全发布的文本
        rec["mask"] = None
        rec["esc"] = ""
        rec["revision"] += 1
        return False

    @staticmethod
    def _reset_reader(rec):
        rec.update(offset=0, text="", esc="", bytes=0, lines=0,
                   decoder=_new_decoder(rec["encoding"]), errors="strict",
                   mask=StreamMask(), sample=b"", ascii=True,
                   revision=rec["revision"] + 1)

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
        if rec["encoding"] == "utf-8" and rec["ascii"] and valid_prefix.isascii():
            rec["encoding"] = "gb18030"
            return None
        # 出错后解码器还留着上一片末尾没解完的字节：一并交给新的解码器
        pending, _ = decoder.getstate()
        rec["errors"] = "replace"
        rec["decoder"] = decoder = _new_decoder(rec["encoding"], errors="replace")
        return decoder.decode(pending + data)

    @staticmethod
    def _append_locked(rec, text):
        """解出的文本先去转义序列，再经流式打码，最后才裁到 TAIL_CHARS 末尾。"""
        text = ANSI_RE.sub("", rec["esc"] + text)
        rec["esc"] = ""
        tail = ANSI_PARTIAL_RE.search(text)
        if tail and len(text) - tail.start() <= _ANSI_HOLD_MAX:
            rec["esc"], text = text[tail.start():], text[:tail.start()]
        rec["ascii"] = rec["ascii"] and text.isascii()
        # 行数按原始输出计：隐藏的私钥/候选主体也算进度，不受打码影响
        rec["lines"] += text.count("\n")
        if text:
            ToolTaskTracker._append_visible_locked(rec, rec["mask"].feed(text))

    @staticmethod
    def _append_visible_locked(rec, shown):
        if shown:
            rec["text"] = (rec["text"] + shown)[-TAIL_CHARS:]

    @staticmethod
    def _event(rec, done=False, status=""):
        return {"job": rec["job"], "tool_use_id": rec["tool_use_id"],
                "task_id": rec["task_id"], "name": rec["name"],
                "input": dict(rec["input"]), "description": rec["description"],
                "background": rec["background"], "text": rec["text"],
                "bytes": rec["bytes"], "lines": rec["lines"],
                "generation": rec["generation"], "revision": rec["revision"],
                "done": done, "status": status}
