"""Monitor：会话注册表、轮询扫描、远程消息/队列、审批协调与事件分发。

以文件路径为键管理 Session；Hosted 常驻进程、HTTP 层都以它为协调中枢。
可替换依赖（config 常量、system 电源操作、util.now_ts 时钟）一律模块属性访问。
"""
import base64
import hashlib
import json
import math
import os
import queue
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter, OrderedDict, deque
from pathlib import Path

from scan_cache import ScanCache
from session_preferences import (APPROVAL_MODES, ApprovalPreferences, EFFORT_LEVELS,
                                 EffortPreferences, ModelPreferences, ProjectStars,
                                 SessionMetadata, UNSET, default_model, effort_args,
                                 model_args, validate_effort, validate_model)
from cc_switch import CCSwitch

from . import config, liveness, system, usage, util
from .util import clip, message_content, message_summary, _arg_present
from .session import Session
from .transcript import (AGENT_ID_RE, classify_user_line, TASK_TOOL_USE_ID_RE,
                         _result_text)
from .hosted import Hosted
from .orphans import OrphanWatcher
from .prompts import PromptTemplates
from .turn_ledger import TurnLedger


# 续跑没跑完的托管回合时发给命令行的提示（原文见设计文档）
RESUME_PROMPT = ("上一轮在服务重启时被打断，没有跑完。你当时启动的命令或操作可能已经完成，"
                 "也可能还在运行：先核对当前状态（文件、进程、命令输出），再从中断处继续；"
                 "已经完成的步骤不要重做。")
# 同一会话的续跑限流：只统计最近 RESUME_WINDOW_SECONDS 秒内的尝试
RESUME_WINDOW_SECONDS = 300
RESUME_MAX_ATTEMPTS = 3


class Monitor:
    def __init__(self, stale_after, webhook=None, permission_timeout=1800):
        # 以文件路径为键：同一 session id 可能出现在多个项目目录（恢复/移动过），
        # 若按 id 键控，两个文件的读取 offset 会互相干扰导致重复计数
        self.sessions = {}           # str(path) -> Session
        self.stale_after = stale_after
        self.webhook = webhook
        # webhook 单 worker 顺序发送：不再每个事件起线程，突发时线程数不受控
        self.webhook_queue = queue.Queue(maxsize=config.WEBHOOK_QUEUE_LIMIT) if webhook else None
        self.webhook_dropped = 0
        self.webhook_dropped_logged = 0.0
        if webhook:
            threading.Thread(target=self._webhook_worker, daemon=True).start()
        self.permission_timeout = permission_timeout
        self.interactions = {}       # request_id -> Interaction
        self.hook_interactions = {}  # session+tool_use -> Interaction（AskUserQuestion 去重）
        self.http_port = 0
        self.hook_token = ""
        self.event_seq = 0
        self.event_lock = threading.Lock()
        self.msg_locks = {}
        self.msg_locks_guard = threading.Lock()
        # 每个转录路径一把扫描锁：同一文件的读取与 offset 提交串行化，
        # 但磁盘 I/O 不再占住 mon.lock（慢盘不阻塞 HTTP 与审批）
        self.scan_locks = {}
        self.scan_locks_guard = threading.Lock()
        self.lock = threading.Lock()
        self.subscribers = []      # list of queue.Queue
        self.first_scan_done = False
        self.msg_cache = {}        # str(path) -> {base, off, buf, msgs, tools} 对话增量缓存
        self.msg_lru = OrderedDict()   # 最近使用的缓存键；末尾为最新，头部优先淘汰
        self.msg_active = Counter()    # 缓存键 -> 正在处理的请求数；活动中的缓存不淘汰
        # 远程发消息 / 托管相关
        self.claude_bin = "claude"
        self.claude_args = []
        self.msg_timeout = 600
        self.jobs = {}             # 注册表归 lock；字段归 job._owner.ready 或 lock
        self.terminal_jobs = deque()  # 首次终态完成顺序，全局保留 100 条
        self.busy = set()          # 正在执行远程消息的 session id
        self.remote_queues = {}    # sid -> deque[(job, text, model)]，非托管一次性消息排队
        self.new_cwd_busy = set()  # 尚未取得 session id 的新会话目录
        self.hosted = {}           # hosted_id -> Hosted（服务托管的常驻进程）
        self.hosted_by_sid = {}    # session id -> Hosted
        # 正在执行的托管回合登记表：服务被杀后重启，表里残留的就是"没跑完"的回合
        self.turn_ledger = TurnLedger(config.CLAUDE_DIR / "claude-sessions" / "hosted-turns.json")
        self.resume_attempts = {}  # sid -> [续跑时刻…]：限流用，内存态、不跨重启
        if self.turn_ledger.error:
            print(f"[hosted] {self.turn_ledger.error}", flush=True)
        else:
            unfinished = len(self.turn_ledger.all())
            if unfinished:
                print(f"[hosted] 上次运行有 {unfinished} 个托管回合没跑完", flush=True)
        self.preferences = ModelPreferences(config.CLAUDE_DIR / "claude-sessions" / "preferences.json")
        self.approvals = ApprovalPreferences(config.CLAUDE_DIR / "claude-sessions" / "approvals.json")
        self.efforts = EffortPreferences(config.CLAUDE_DIR / "claude-sessions" / "efforts.json")
        self.metadata = SessionMetadata(config.CLAUDE_DIR / "claude-sessions" / "session-metadata.json")
        self.project_stars = ProjectStars(config.CLAUDE_DIR / "claude-sessions" / "project-stars.json")
        self.prompts = PromptTemplates(
            config.CLAUDE_DIR / "claude-sessions" / "prompt-templates.json")
        self.cc_switch = CCSwitch(config.CLAUDE_DIR)
        # 子代理转录默认不扫描；需要时通过 --scan-subagents 或 include_subagents=1 加载
        self.scan_subagents = False
        self.subagent_scan_lock = threading.Lock()
        self.subagents_loaded_at = 0.0
        # 扫描缓存延迟初始化：只调用 handle_line 的测试不会读写真实缓存文件
        self.scan_cache = None
        self.scan_cache_entries = {}
        self.cache_dirty = False
        self.last_cache_save = 0.0
        # 旧扫描缓存的用量重算：没有 usage_v 的条目恢复后登记一个任务，由单条守护
        # 线程按登记顺序把缓存 offset 之前的用量重算一遍再并回会话；
        # 独立子代理转录的首读（任务带 "agent" 标签）共用这条线程和队列；
        # usage_recount_inline 供测试在登记时同步执行，不依赖线程时序
        self.usage_recount_inline = False
        self.usage_recount_queue = queue.Queue()
        self.usage_recount_thread = None
        self.usage_recount_thread_lock = threading.Lock()
        self.usage_recounted = 0
        self.agent_usage_scanned = 0      # 本次运行已首读并入的子代理转录份数
        # 转录被清理后留下来的用量汇总（usage-history.json）：首次用到时加载，并入新条目后替换
        self._usage_history = None
        # 并入历史失败的已清理条目：随扫描缓存一起落盘，下次启动再并（否则首轮落盘就把它们丢掉）
        self._unarchived_usage = {}
        # 本次运行是否已经检查过"转录被清理"的缓存条目（只在首轮扫描结束后做一次）
        self._usage_archive_checked = False
        self.shutdown_event = threading.Event()
        # 定时睡眠：内存态 threading.Timer，服务重启不恢复
        self.sleep_timer_lock = threading.Lock()
        self.sleep_timer = None
        self.sleep_timer_deadline = None
        # 干活时推迟睡眠：仅跟随 working 状态持有，进程退出自动失效；
        # 开关本身持久化，默认关
        self.keep_awake = self._load_keep_awake_pref()
        self.awake_held = False
        self.last_awake_check = 0.0
        # 孤儿进程观察：托管退出后仍存活的后代进程
        self.orphans = OrphanWatcher()
        self.last_orphan_sample = 0.0
        # 外部 CLI 存活探测：低频率读取 ~/.claude/sessions/<pid>.json
        self.cli_live = {}
        self.last_liveness_scan = 0.0

    def _keep_awake_pref_path(self):
        return config.CLAUDE_DIR / "claude-sessions" / "power.json"

    def _load_keep_awake_pref(self):
        try:
            data = json.loads(self._keep_awake_pref_path().read_text(encoding="utf-8"))
            return bool(data.get("keep_awake"))
        except (OSError, ValueError):
            return False

    def set_keep_awake(self, enabled):
        """开关「有会话工作时阻止系统自动睡眠」；立即按当前状态评估一次。"""
        if enabled and not system.keep_awake_supported():
            return 400, {"error": "当前平台不支持推迟睡眠"}
        self.keep_awake = bool(enabled)
        path = self._keep_awake_pref_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"keep_awake": self.keep_awake}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            print(f"[system] 保存推迟睡眠开关失败: {e}", flush=True)
        self._apply_keep_awake()
        return 200, {"keep_awake": self.keep_awake, "awake_held": self.awake_held}

    def _keep_awake_needed(self):
        if not self.keep_awake:
            return False
        now = util.now_ts()
        with self.lock:
            return any(s.state == "working" and s.last_event_ts
                       and now - s.last_event_ts <= self.stale_after
                       for s in self.unique_sessions())

    def _apply_keep_awake(self):
        needed = self._keep_awake_needed()
        if needed == self.awake_held:
            return
        try:
            system.set_keep_awake(needed)
            self.awake_held = needed
            print(f"[system] 推迟睡眠 {'开启（有会话工作中）' if needed else '解除'}", flush=True)
        except (OSError, system.SystemInfoUnavailable) as e:
            print(f"[system] 推迟睡眠设置失败: {e}", flush=True)

    def with_metadata(self, summary):
        """仅装饰公开投影，不修改 Session/title/扫描缓存。"""
        if summary is not None:
            summary.update(self.metadata.get(summary["id"]))
        return summary

    def set_project_starred(self, cwd, starred):
        """设置项目星标并广播；星标只影响看板侧栏顺序，不改转录或扫描缓存。"""
        cwd, starred_projects, revision, changed = self.project_stars.set(cwd, starred)
        # transient：只给在线看板同步排序，不写会话 recent，也不投递 webhook。
        # revision 让客户端能丢弃乱序到达的旧列表；无实际变化时不广播。
        if changed:
            self.emit(None, "projects_starred_changed",
                      {"starred": starred_projects, "revision": revision}, transient=True)
        return {"cwd": cwd, "starred": starred, "starred_projects": starred_projects,
                "revision": revision}

    def set_sleep_timer(self, minutes):
        """设定/替换定时睡眠（minutes 分钟后执行 sleep 动作）；0 取消。
        返回剩余秒数，无定时时为 None。"""
        with self.sleep_timer_lock:
            if self.sleep_timer is not None:
                self.sleep_timer.cancel()
            self.sleep_timer = None
            self.sleep_timer_deadline = None
            if minutes:
                self.sleep_timer_deadline = util.now_ts() + minutes * 60
                self.sleep_timer = threading.Timer(minutes * 60, self._fire_sleep_timer)
                self.sleep_timer.daemon = True
                self.sleep_timer.start()
        return self.sleep_timer_remaining()

    def sleep_timer_remaining(self):
        """剩余秒数（向上取整），无定时时为 None。"""
        with self.sleep_timer_lock:
            if self.sleep_timer_deadline is None:
                return None
            return max(0, math.ceil(self.sleep_timer_deadline - util.now_ts()))

    def _fire_sleep_timer(self):
        # 先清状态再执行：睡醒后查询不会看到残留定时；执行失败只记日志（Timer 线程无人接异常）。
        # 身份校验：fire 与 set 锁窗口竞态时（旧 Timer 的 cancel 已来不及），这里自己已被
        # 新定时替换，作废本轮——不清掉新装的状态，也不二次睡眠
        with self.sleep_timer_lock:
            if self.sleep_timer is not threading.current_thread():
                return
            self.sleep_timer_deadline = None
            self.sleep_timer = None
        try:
            system.spawn_power("sleep")
        except (OSError, ValueError) as e:
            print(f"[system] 定时睡眠执行失败：{e}", flush=True)

    def by_sid(self, sid):
        """按 session id 查找；同名取最近活跃的一个。"""
        best = None
        for s in self.sessions.values():
            if s.id == sid and (best is None or s.last_event_ts > best.last_event_ts):
                best = s
        return best

    def unique_sessions(self, include_subagents=False):
        """按 session id 去重后的会话列表（同名取最近活跃的）。"""
        best = {}
        for s in self.sessions.values():
            cur = best.get(s.id)
            if cur is None or s.last_event_ts > cur.last_event_ts:
                best[s.id] = s
        return [s for s in best.values() if include_subagents or not s.is_subagent]

    def project_map(self, extra=()):
        """会话 cwd -> 归并后的项目根目录。

        先剥掉 worktree 后缀，再把子目录里的会话归并到最外层的
        祖先项目（即本身也有会话的最短祖先路径），
        如 <proj>/web -> <proj>、<proj>/desktop_app -> <proj>。
        extra 是不在会话表里、也要一起参与归并的 cwd（如已被清理的会话）。
        """
        cwds = {util.project_root(s.cwd) for s in self.sessions.values() if s.cwd}
        cwds |= {util.project_root(c) for c in extra if c}
        norm = {c: c.replace("\\", "/").rstrip("/").lower() for c in cwds}

        def root_of(cwd):
            n = norm[cwd]
            best = None   # 最短祖先 = 根目录
            for other, on in norm.items():
                if on != n and n.startswith(on + "/"):
                    if best is None or len(on) < len(norm[best]):
                        best = other
            return best or cwd

        return {c: root_of(c) for c in cwds}

    def project_of(self, sess, pmap):
        return pmap.get(util.project_root(sess.cwd))

    def known_project_cwd(self, cwd):
        if not isinstance(cwd, str) or not cwd:
            return False
        try:
            target = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        with self.lock:
            pmap = self.project_map()
            known = {Path(s.cwd).expanduser().resolve() for s in self.sessions.values() if s.cwd}
            known.update(Path(util.project_root(s.cwd)).expanduser().resolve()
                         for s in self.sessions.values() if s.cwd)
            known.update(Path(root).expanduser().resolve() for root in pmap.values() if root)
            known.update(Path(h.cwd).expanduser().resolve() for h in self.hosted.values() if h.cwd)
        return target in known and target.is_dir()

    # ---------- 远程给会话发消息 ----------
    def _selected_model(self, sid, model=UNSET):
        if model is UNSET:
            return self.preferences.get(sid)
        model = validate_model(model)
        self.preferences.set(sid, model)
        return model

    def send_message(self, sid, text, force=False, model=UNSET, images=None):
        try:
            content = message_content(text, images)
        except ValueError as e:
            return 400, {"error": str(e)}
        # 子代理默认懒加载；这里补加载以保留“只读、拒绝发送”的 400 语义
        self.ensure_subagent(sid)
        with self.lock:
            h = self.hosted_by_sid.get(sid)
            sess = self.by_sid(sid)
        cwd = h.cwd if h and h.status != "exited" else sess.cwd if sess else None
        if not sess and not h:
            return 404, {"error": "session not found"}
        if sess and sess.is_subagent:
            return 400, {"error": "子代理会话只读，不能发送消息"}
        if not cwd or not os.path.isdir(cwd):
            return 400, {"error": f"session cwd unavailable: {cwd}"}
        with self.cc_switch.operation(cwd):
            return self._send_message_locked(sid, content, force, model)

    def _send_message_locked(self, sid, text, force=False, model=UNSET):
        """给会话发消息；model 是该会话后续发送的模型覆盖。"""
        try:
            selected = validate_model(self.preferences.get(sid) if model is UNSET else model)
        except ValueError as e:
            return 400, {"error": str(e)}
        h = self.hosted_by_sid.get(sid)
        if h and h.needs_rehost and h.status != "exited":
            return 409, {"error": "项目 local 配置已更改；请退出托管后重新托管以加载新配置"}
        if h and h.status != "exited" and (h.alive() or h.control_failed or h.stopping):
            try:
                if model is not UNSET:
                    self.preferences.set(sid, selected)
                return h.send(text, selected)
            except ValueError as e:
                return 500, {"error": str(e)}
        with self.lock:
            sess = self.by_sid(sid)
            if not sess:
                return 404, {"error": "session not found"}
            if not sess.cwd or not os.path.isdir(sess.cwd):
                return 400, {"error": f"session cwd unavailable: {sess.cwd}"}
        try:
            if model is not UNSET:
                self.preferences.set(sid, selected)
        except ValueError as e:
            return 500, {"error": str(e)}
        job = self._new_job(sid, text, selected)
        with self.lock:
            queued = sid in self.busy
            if queued and len(self.remote_queues.get(sid, ())) >= config.REMOTE_QUEUE_LIMIT:
                error, code = "remote message queue is full", 429
            elif not queued and sess.summary(self.stale_after)["state"] == "working" and not force:
                error, code = "session is working; retry when idle, or pass force=true", 409
            else:
                error = None
            if error:
                self._terminal_job_locked(job, "failed", error=error)
            elif queued:
                self.remote_queues.setdefault(sid, deque()).append((job, text, selected))
            else:
                self.busy.add(sid)
                job["status"] = "running"
            status = job["status"]
        self.queue_changed(sid)
        if error:
            return code, {"error": error}
        if not queued:
            threading.Thread(target=self._run_job, args=(sess, job, text, selected), daemon=True).start()
        return 202, {"job_id": job["id"], "status": status}

    def _run_job(self, sess, job, text, selected_model=None):
        self.emit(sess, "remote_message_sent", {"job": job["id"], "text": job["text"]})
        cmd = [self.claude_bin, "-p", f"--resume={sess.id}", "--output-format", "json"]
        cmd += model_args(self.claude_args, selected_model)
        print(f"[msg] job {job['id']} 会话 {sess.id} 开始: {job['text']}", flush=True)
        self._exec(job, cmd, sess.cwd, text)
        with self.lock:
            completed = self._job_public(job)
        print(f"[msg] job {completed['id']} {completed['status']}"
              + (f": {completed['error']}" if completed["error"] else f" {clip(completed['result'] or '', 120)}"), flush=True)
        self.emit(sess, "remote_message_done", {"job": completed["id"], "status": completed["status"],
                                                "error": completed["error"],
                                                "result": clip(completed["result"] or "", 300)})
        next_item = None
        with self.lock:
            pending = self.remote_queues.get(sess.id)
            if pending:
                next_item = pending.popleft()
                next_item[0]["status"] = "running"
                if not pending:
                    self.remote_queues.pop(sess.id, None)
            else:
                self.busy.discard(sess.id)
        with self.lock:
            if job.get("finished_at") is not None:
                self._register_terminal_locked(job)  # 兼容替换 _exec 的本地执行器
        self.queue_changed(sess.id)
        if next_item:
            next_job, next_text, next_model = next_item
            threading.Thread(target=self._run_job,
                             args=(sess, next_job, next_text, next_model), daemon=True).start()

    def _exec(self, job, cmd, cwd, text):
        """同步跑一轮；结果先存局部，最终在 owner 锁下一次提交。"""
        result, result_sid, error = None, None, None
        stream_json = isinstance(text, list)
        try:
            # 带图片时输入/输出都必须是 stream-json；CLI 拒绝 stream-json 输入 + json 输出。
            if stream_json:
                # 用户 --claude-args 里同名参数也要移除，保证最终协议只有一组。
                for name in ("--input-format", "--output-format"):
                    filtered, skip = [], False
                    for arg in cmd:
                        if skip:
                            skip = False
                        elif arg == name:
                            skip = True
                        elif not arg.startswith(name + "="):
                            filtered.append(arg)
                    cmd = filtered
                cmd += ["--input-format", "stream-json",
                        "--output-format", "stream-json"]
                if not _arg_present(cmd, "--verbose"):
                    cmd.append("--verbose")
                text = json.dumps({"type": "user", "message": {
                    "role": "user", "content": text}}, ensure_ascii=False) + "\n"
            # 环境变量原样继承，所以 ANTHROPIC_BASE_URL / ANTHROPIC_API_KEY 等自定义配置同样生效
            # 显式 utf-8：Windows 中文系统默认是 gbk，会把中文消息和回复弄乱
            p = subprocess.run(cmd, input=text, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               cwd=cwd, timeout=self.msg_timeout,
                               env=util.child_env(cwd=cwd))
            out = p.stdout.strip()
            try:
                if stream_json:
                    data = None
                    for raw in out.splitlines():
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict) and event.get("type") == "result":
                            data = event
                    if data is None:
                        error = clip("Claude 未返回 result 事件: " + (p.stderr or out), 500)
                else:
                    data = json.loads(out)
                if data is not None:
                    result = data.get("result")
                    result_sid = data.get("session_id")
                    job["terminal_reason"] = data.get("terminal_reason")
                    job["api_error_status"] = data.get("api_error_status")
                    if data.get("is_error") or p.returncode != 0:
                        error = util.result_error_text(data, p.stderr or out)
            except json.JSONDecodeError:
                result = clip(out, 2000)
                if p.returncode != 0:
                    error = clip(p.stderr or out, 500)
        except FileNotFoundError:
            error = f"找不到命令 {self.claude_bin!r}，请用 --claude-bin 指定路径"
        except subprocess.TimeoutExpired:
            error = f"超时（{self.msg_timeout}s）"
        except Exception as e:
            error = str(e)
        finally:
            with self.lock:
                self._terminal_job_locked(job, "failed" if error else "done",
                                          result=result, result_session_id=result_sid, error=error,
                                          session=job["session"] or result_sid)
                sid = job["session"]
            self.queue_changed(sid)

    def new_session(self, cwd, text, model=UNSET, images=None):
        """在 cwd 启动一个全新会话；返回 job_id。"""
        try:
            content = message_content(text, images)
        except ValueError as e:
            return 400, {"error": str(e)}
        if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
            return 400, {"error": f"cwd unavailable: {cwd}"}
        try:
            selected = validate_model(None if model is UNSET else model)
        except ValueError as e:
            return 400, {"error": str(e)}
        operation = self.cc_switch.operation(cwd)
        with operation:
            key = os.path.normcase(str(Path(cwd).resolve()))
            with self.lock:
                if key in self.new_cwd_busy:
                    return 409, {"error": "该目录的新会话仍在运行，请稍后再试"}
                self.new_cwd_busy.add(key)
            job = self._new_job(None, content, selected)
            with self.lock:
                job["status"] = "running"
            threading.Thread(target=self._run_new_job, args=(cwd, job, content, selected, key), daemon=True).start()
        return 202, {"job_id": job["id"], "status": "running"}

    def _run_new_job(self, cwd, job, text, selected_model=None, cwd_key=None):
        try:
            cmd = [self.claude_bin, "-p", "--output-format", "json"]
            cmd += model_args(self.claude_args, selected_model)
            print(f"[msg] job {job['id']} 新会话 (cwd={cwd}) 开始: {job['text']}", flush=True)
            self._exec(job, cmd, cwd, text)
            sid = job.get("result_session_id")
            if sid and selected_model is not None:
                try:
                    self.preferences.bind(sid, selected_model)
                except ValueError as e:
                    with self.lock:
                        job["preference_error"] = str(e)
            print(f"[msg] job {job['id']} {job['status']} 新会话={sid}"
                  + (f": {job['error']}" if job["error"] else ""), flush=True)
        finally:
            if cwd_key:
                with self.lock:
                    self.new_cwd_busy.discard(cwd_key)

    def _new_job(self, sid, text, selected_model=None, owner=None):
        job = {"id": secrets.token_hex(6), "session": sid, "status": "queued",
               "started_at": util.now_ts(), "finished_at": None,
               "text": clip(message_summary(text), 200),
               "requested_model": selected_model, "_owner": owner,
               "result": None, "error": None, "result_session_id": None}
        with self.lock:
            self.jobs[job["id"]] = job
        return job

    def _terminal_job_locked(self, job, status, **fields):
        """调用者持有字段 owner 锁；唯一允许的嵌套方向为 ready → lock。"""
        if job.get("finished_at") is not None:
            return False
        job.update(fields, status=status, finished_at=util.now_ts())
        self._register_terminal_locked(job)
        return True

    def _register_terminal_locked(self, job):
        def register():
            if job.get("_terminal_registered"):
                return
            job["_terminal_registered"] = True
            self.terminal_jobs.append(job["id"])
            while len(self.terminal_jobs) > 100:
                self.jobs.pop(self.terminal_jobs.popleft(), None)
        if job.get("_owner") is None:
            register()  # 非托管调用者已持有 Monitor.lock（不可重入）
        else:
            with self.lock:
                register()

    @staticmethod
    def _job_public(job):
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def job_snapshot(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
        if job is None:
            return None
        owner = job.get("_owner")
        with owner.ready if owner else self.lock:
            return self._job_public(job)

    @staticmethod
    def _job_summary(job, position=None):
        return {"id": job["id"], "status": job["status"], "text": job["text"],
                "requested_model": job["requested_model"], "created_at": job["started_at"],
                "finished_at": job["finished_at"], "error": job["error"],
                "cancellable": position is not None and job["status"] == "queued",
                "position": position}

    def session_jobs(self, sid):
        # 仅注册表引用在 lock 下取得；各 owner 的字段/队列在同一锁下投影。
        with self.lock:
            refs = list(self.jobs.values())
            known = self.by_sid(sid) is not None or sid in self.hosted_by_sid
        groups = {}
        for job in refs:
            groups.setdefault(job.get("_owner"), []).append(job)
        result = {"session": sid, "running": [], "queued": [], "recent": []}
        for owner, jobs in groups.items():
            with owner.ready if owner else self.lock:
                pending = list(owner.pending) if owner else self.remote_queues.get(sid, ())
                # 托管队列里包含正在执行的当前 job，排队序号只数它后面的消息
                if owner:
                    pending = [item for item in pending if item[1] is not owner.current]
                positions = {item[1 if owner else 0]["id"]: n
                             for n, item in enumerate(pending, 1)}
                for job in jobs:
                    if job["session"] != sid:
                        continue
                    known = True
                    bucket = ("recent" if job["finished_at"] is not None else
                              "running" if job["status"] == "running" else "queued")
                    result[bucket].append(self._job_summary(job, positions.get(job["id"])))
        result["queued"].sort(key=lambda j: (j["position"] is None, j["position"] or 0, j["created_at"]))
        result["recent"].sort(key=lambda j: j["finished_at"], reverse=True)
        result["recent"] = result["recent"][:20]
        return (200, result) if known else (404, {"error": "session not found"})

    def cancel_job(self, sid, jid):
        self.ensure_subagent(sid)
        with self.lock:
            sess = self.by_sid(sid)
            job = self.jobs.get(jid)
        if sess and sess.is_subagent:
            return 400, {"error": "子代理会话只读，不能取消消息"}
        if job is None:
            return 404, {"error": "job not found"}
        owner = job.get("_owner")
        if owner is not None:
            # 托管消息可能已经写进 CLI 的命令队列，取消要经 control 请求撤回
            return owner.cancel_queued(job, sid)
        with self.lock:
            if job["session"] != sid:
                return 404, {"error": "job not found"}
            if job["status"] == "cancelled":
                return 200, self._job_summary(job)
            pending = self.remote_queues.get(sid, ())
            item = next((item for item in pending if item[0] is job), None)
            if job["status"] != "queued" or item is None:
                return 409, {"error": "job is already claimed or finished"}
            pending.remove(item)
            if not pending:
                self.remote_queues.pop(sid, None)
            self._terminal_job_locked(job, "cancelled")
            summary = self._job_summary(job)
        self.queue_changed(sid)
        return 200, summary

    def queue_changed(self, sid):
        with self.lock:
            sess = self.by_sid(sid)
        if sess:
            self.emit(sess, "queue_changed", {"session": sid})

    def host_session(self, cwd, resume_id, text, force=False, model=UNSET,
                     approval=None, effort=UNSET, images=None, resume_source=None):
        try:
            content = message_content(text, images)
        except ValueError as e:
            return 400, {"error": str(e)}
        # 子代理默认懒加载；补加载以保留“只读、拒绝托管”的 400 语义
        if resume_id:
            self.ensure_subagent(resume_id)
        with self.lock:
            sess = self.by_sid(resume_id) if resume_id else None
        target = cwd or (sess.cwd if sess else None)
        if not isinstance(target, str) or not target or not os.path.isdir(target):
            return 400, {"error": f"cwd unavailable: {target}"}
        with self.cc_switch.operation(target):
            return self._host_session_locked(cwd, resume_id, content, force, model,
                                             approval, effort, resume_source=resume_source)

    def _host_session_locked(self, cwd, resume_id, text, force=False, model=UNSET,
                             approval=None, effort=UNSET, resume_source=None):
        """启动并托管常驻进程；resume_id 为空则新建会话。

        resume_source 是续跑时被销掉的那条记录（{"sid", "rec"}），原样交给 Hosted：
        续跑消息真正写进命令行之前进程就没了的话，由它放回去。
        """
        if approval is not None and approval not in APPROVAL_MODES:
            return 400, {"error": "approval 必须是 ask / auto / full / plan / acceptEdits"}
        try:
            selected = validate_model(self.preferences.get(resume_id) if model is UNSET and resume_id
                                     else None if model is UNSET else model)
        except ValueError as e:
            return 400, {"error": str(e)}
        if effort is not UNSET:
            try:
                selected_effort = validate_effort(effort)
            except ValueError as e:
                return 400, {"error": str(e)}
        else:
            selected_effort = self.efforts.get(resume_id) if resume_id else None
        with self.lock:
            sess = self.by_sid(resume_id) if resume_id else None
            if resume_id and not sess:
                return 404, {"error": "session not found"}
            if sess and sess.is_subagent:
                return 400, {"error": "子代理会话只读，不能托管"}
            old = self.hosted_by_sid.get(resume_id) if resume_id else None
            if old and old.proc and old.proc.poll() is None:
                return 409, {"error": "session is already hosted", "hosted_id": old.hid}
            if resume_id and resume_id in self.busy:
                return 409, {"error": "a remote message is already running for this session"}
            cwd = cwd or (sess.cwd if sess else None)
            if not cwd or not os.path.isdir(cwd):
                return 400, {"error": f"cwd unavailable: {cwd}"}
            if sess and sess.summary(self.stale_after)["state"] == "working" and not force:
                return 409, {"error": "session is working (maybe open in a terminal); "
                                      "close it first, or pass force=true"}
        if model is not UNSET and resume_id:
            try:
                self.preferences.set(resume_id, selected)
            except ValueError as e:
                return 500, {"error": str(e)}
        if effort is not UNSET and resume_id:
            try:
                self.efforts.set(resume_id, selected_effort)
            except ValueError as e:
                return 500, {"error": str(e)}
        h = Hosted(self, cwd, resume_id, selected,
                   approval=approval or (self.approvals.get(resume_id) if resume_id else "full"),
                   effort=selected_effort, resume_source=resume_source)
        try:
            code, resp = h.start(text)
        except FileNotFoundError:
            return 500, {"error": f"找不到命令 {self.claude_bin!r}，请用 --claude-bin 指定路径"}
        except Exception as e:
            return 500, {"error": str(e)}
        with self.lock:
            self.hosted[h.hid] = h
            # 新会话预生成的 id 也要立刻可路由，避免 init 到达前的竞态
            if h.session_id:
                self.hosted_by_sid[h.session_id] = h
            if resume_id:
                self.hosted_by_sid[resume_id] = h
        resp["hosted_id"] = h.hid
        print(f"[hosted] {h.hid} 启动 (cwd={cwd}, resume={resume_id or '新会话'})", flush=True)
        return code, resp

    # ---------- 没跑完的托管回合 ----------
    def interrupted_info(self, sess):
        """这个会话有没有"没跑完的托管回合"；已经不算数的记录顺手销掉。

        算被打断要同时满足：登记表里有它的记录、没有活着的托管进程、没有别的
        命令行进程开着这个会话、中断之后没有再正常收尾过回合
        （last_turn_end_ts >= started_at 说明用户已在别处让它继续过）。
        列表与快照每次轮询都会调用：进程还活着时记录必须原样留着——那就是
        正在执行的这一轮，销掉它，服务随后被杀时就认不出来了。
        """
        rec = self.turn_ledger.get(sess.id)
        if not rec:
            return None
        hosted = self.hosted_by_sid.get(sess.id)
        if (hosted and hosted.alive()) or sess.cli_live:
            # 托管进程还在跑这一轮，或用户已在终端里开着这个会话接着干：
            # 都不算被打断，等它结束后再判断
            return None
        # 中断之后回合正常收尾过：turn_duration，或助手的 end_turn（托管/SDK 模式的
        # 命令行不写前者）。被硬杀后残留的命令行会把正在跑的这一轮做完
        finished_at = max(sess.last_turn_end_ts or 0, sess.last_end_turn_ts or 0)
        if (finished_at or 0) >= rec["started_at"]:
            self.turn_ledger.discard(sess.id)
            return None
        return {"started_at": rec["started_at"], "prompt": rec["prompt"], "approval": rec["approval"],
                "effort": rec["effort"], "model": rec["model"]}

    def resume_interrupted(self, sid):
        """重新托管被打断的会话并发续跑提示；按会话保存的模型、审批档、思考档来。

        返回 (code, resp)：404 会话不存在；409 没有被打断的回合；429 限流；
        其余是 host_session 的结果。没续上（目录没了、启动失败…）时把记录放回去，
        横幅还在。接口返回 202 之后、续跑消息写进命令行之前进程就退出的情况由
        Hosted 放回（resume_source）：start() 不等握手，这里看不到那种失败。
        """
        with self.lock:
            sess = self.by_sid(sid)
            if not sess:
                return 404, {"error": "session not found"}
            if not self.interrupted_info(sess):
                return 409, {"error": "该会话没有被中断的托管回合"}
            now = util.now_ts()
            recent = [t for t in self.resume_attempts.get(sid, [])
                      if now - t < RESUME_WINDOW_SECONDS]
            if len(recent) >= RESUME_MAX_ATTEMPTS:
                return 429, {"error": f"{RESUME_WINDOW_SECONDS // 60} 分钟内最多续跑 "
                                      f"{RESUME_MAX_ATTEMPTS} 次，稍后再试"}
            rec = self.turn_ledger.get(sid)
            self.resume_attempts[sid] = recent + [now]
            self.turn_ledger.discard(sid)      # 先销掉：新进程一开始执行就会登记新的回合
            # 审批档优先用会话保存的；没保存过就沿用被打断那一轮实际在用的——
            # 回落成默认的"全部允许"等于悄悄放宽权限
            approval = self.approvals.get(sid, None)
            if approval is None and rec.get("approval") in APPROVAL_MODES:
                approval = rec["approval"]
        try:
            code, resp = self.host_session(rec["cwd"], sid, RESUME_PROMPT, force=True,
                                           approval=approval,
                                           resume_source={"sid": sid, "rec": rec})
        except Exception:
            self.turn_ledger.begin(sid, rec)   # 启动过程本身抛了错：同样把记录放回去
            raise
        if code != 202:
            self.turn_ledger.begin(sid, rec)   # 没续上：记录放回去，横幅还在
        elif approval is not None and self.approvals.get(sid, None) is None:
            # 审批档来自登记而不是偏好：记下来，下拉显示的才是续跑真正在用的那一档
            try:
                self.approvals.bind(sid, approval)
            except ValueError:
                pass
        return code, resp

    def dismiss_interrupted(self, sid):
        """用户点"忽略"：销掉记录。只看登记表，不查会话。"""
        if self.turn_ledger.discard(sid):
            return 200, {"ok": True}
        return 409, {"error": "该会话没有被中断的托管回合"}

    def _prune_turn_ledger(self):
        """清掉认不出归属的回合记录（转录已被清理、进程刚起就没了）：没人能再续跑它，
        留着只会在每次启动时都报一次。登记表很小，每轮扫描都看一眼。

        两种情况先留着：进程还活着的托管会话（新会话的转录可能还没写出来）、
        登记不到 config.TURN_LEDGER_GRACE_SECONDS 秒的（转录可能还没被扫到）。
        """
        now = util.now_ts()
        stale = []
        with self.lock:
            for sid, rec in self.turn_ledger.all().items():
                if self.by_sid(sid) or now - rec["started_at"] < config.TURN_LEDGER_GRACE_SECONDS:
                    continue
                hosted = self.hosted_by_sid.get(sid)
                if hosted and hosted.alive():
                    continue
                stale.append(sid)
            for sid in stale:
                self.turn_ledger.discard(sid)
        if stale:
            print(f"[hosted] 清掉 {len(stale)} 条认不出归属的回合记录（转录已不在）", flush=True)

    # ---------- 权限审批 ----------
    def hook_command(self):
        # hook 命令必须指向项目根的入口 monitor.py（本文件在包内，__file__ 不是入口）
        entry = Path(__file__).resolve().parent.parent / "monitor.py"
        args = [sys.executable, str(entry), "hook",
                "--port", str(self.http_port), "--token", self.hook_token,
                # 0 传给客户端表示无限等待，与服务端审批语义一致
                "--timeout", str(self.permission_timeout)]
        if os.name == "nt":
            # Claude Code 在 Windows 上经 Git Bash 执行 hook，反斜杠路径会被 bash
            # 当转义吃掉（F:\code\... → F:code... → exit 127），必须换成正斜杠
            return subprocess.list2cmdline(args).replace("\\", "/")
        return shlex.join(args)

    def pending_interactions(self, sid=None):
        with self.lock:
            items = [i.public() for i in self.interactions.values()
                     if i.state == "pending" and (sid is None or i.session_id == sid)]
        return sorted(items, key=lambda item: item["created_at"])

    def interrupt_session(self, sid):
        with self.lock:
            h = self.hosted_by_sid.get(sid)
        if not h or not h.alive():
            return 409, {"error": "session is not hosted"}
        return h.interrupt()

    def set_fast(self, sid, on):
        """切换托管会话的 fast mode（/fast）。会话级，不持久化：CLI 语义即
        "this session only"，与计费相关，重托管后回到关闭。"""
        with self.lock:
            h = self.hosted_by_sid.get(sid)
        if not h or not h.alive():
            return 409, {"error": "fast 仅托管会话支持"}
        return h.set_fast(on)

    def set_approval(self, sid, mode):
        """先切换活动托管进程，成功后再持久化，避免失败时磁盘与内存不一致。"""
        if mode not in APPROVAL_MODES:
            return 400, {"error": "approval 必须是 ask / auto / full / plan / acceptEdits"}
        with self.lock:
            h = self.hosted_by_sid.get(sid)
        if h and h.alive():
            try:
                h.set_approval(mode)
            except (RuntimeError, TimeoutError) as e:
                return 409, {"error": f"实时切换失败: {e}"}
        try:
            self.approvals.set(sid, mode)
        except ValueError as e:
            return 500, {"error": str(e)}
        return 200, {"approval": mode}

    def set_effort(self, sid, level):
        """保存思考档位；托管中先在线切换，失败不回滚保存（重托管后生效）。"""
        try:
            normalized = validate_effort(level)
        except ValueError as e:
            return 400, {"error": str(e)}
        with self.lock:
            h = self.hosted_by_sid.get(sid)
        warning = None
        if h and h.alive():
            try:
                h.set_effort(normalized)
            except (RuntimeError, TimeoutError, ValueError) as e:
                warning = f"在线切换失败（已保存，重托管后生效）: {e}"
        try:
            self.efforts.set(sid, normalized)
        except ValueError as e:
            return 500, {"error": str(e)}
        resp = {"effort": normalized or "default"}
        if warning:
            resp["warning"] = warning
        return 200, resp

    def respond_interaction(self, iid, body):
        if not isinstance(body, dict):
            return 400, {"error": "invalid JSON body"}
        behavior = body.get("behavior")
        if behavior not in ("allow", "deny"):
            return 400, {"error": "behavior 必须是 allow 或 deny"}
        scope = body.get("scope", "once")
        if scope not in ("once", "always"):
            return 400, {"error": "scope 必须是 once 或 always"}
        if scope == "always" and behavior != "allow":
            return 400, {"error": "scope=always 只能用于 allow"}
        with self.lock:
            inter = self.interactions.get(iid)
            if inter is None:
                return 404, {"error": "interaction not found"}
            if inter.state != "pending":
                return 409, {"error": "interaction already resolved"}
            if scope == "always" and not inter.allow_always:
                return 400, {"error": "该请求不允许始终允许"}
            if inter.kind == "choice" and behavior == "allow":
                answers = body.get("answers")
                if not isinstance(answers, dict):
                    return 400, {"error": "choice 必须提供 answers"}
                normalized = {}
                for question in inter.questions:
                    if not isinstance(question, dict) \
                            or not isinstance(question.get("question"), str):
                        return 400, {"error": "问题格式无效"}
                    text = question["question"]
                    answer = answers.get(text)
                    if not isinstance(answer, str) or not answer.strip():
                        return 400, {"error": f"缺少问题答案: {text}"}
                    normalized[text] = answer.strip()
                inter.answers = normalized
            reason = body.get("reason")
            reason = clip(reason, 500) if isinstance(reason, str) else None
            if not inter.resolve(behavior, scope, reason):
                return 409, {"error": "interaction already resolved"}
        return 200, inter.public()

    # ---------- 事件分发 ----------
    def next_seq(self):
        with self.event_lock:
            self.event_seq += 1
            return self.event_seq

    def emit(self, sess, kind, data, transient=False):
        if not self.first_scan_done:   # 首次扫描只回放历史状态，不推送
            return
        ev = {"ts": util.now_ts(), "seq": self.next_seq(),
              "session": sess.id if sess else None, "type": kind, "data": data}
        if not transient and sess is not None:
            sess.recent.append(ev)
        for q in list(self.subscribers):
            try:
                q.put_nowait(ev)
            except queue.Full:
                # 不再静默丢事件：客户端无法察觉缺口，看板会悄悄过期。
                # 标记溢出让 SSE 循环断开连接，客户端重连后走 snapshot 全量对账
                q.overflowed = True
        if self.webhook and not transient:
            try:
                self.webhook_queue.put_nowait(ev)
            except queue.Full:
                self._note_webhook_drop()

    def _note_webhook_drop(self):
        """队列满时丢弃新事件；计数限频打印，避免日志刷屏。"""
        self.webhook_dropped += 1
        now = util.now_ts()
        if now - self.webhook_dropped_logged > 60:
            dropped = self.webhook_dropped
            self.webhook_dropped_logged = now
            print(f"[webhook] 队列已满，累计丢弃 {dropped} 个事件", flush=True)

    def _webhook_worker(self):
        while True:
            try:
                ev = self.webhook_queue.get(timeout=1)
            except queue.Empty:
                # 关闭后不再无限等待新事件；已排队事件在下一轮取完
                if self.shutdown_event.is_set():
                    return
                continue
            self._post(ev)

    def _post(self, ev):
        try:
            req = urllib.request.Request(
                self.webhook,
                data=json.dumps(ev, ensure_ascii=False).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            print(f"[webhook] 失败: {e}")

    # ---------- 解析一行转录 ----------
    def _set_working(self, sess):
        sess.state = "working"

    def _set_idle(self, sess):
        if sess.state == "idle":
            return
        sess.state = "idle"
        sess.activity = None
        # 回合时长近似为最后用户输入到回合结束；供前端过滤短回合通知。
        # api_error 让前端区分"正常完成"和"重试耗尽后的错误收尾"，
        # 后者不能立刻清掉刚显示的错误横幅。
        duration = max(0, util.now_ts() - sess.last_input_ts) if sess.last_input_ts else None
        error = sess.last_api_error if sess.last_api_error else None
        self.emit(sess, "turn_finished", {"last": sess.last_assistant, "duration": duration,
                                          "api_error": bool(error),
                                          "error": (error or {}).get("text")})

    def _set_activity(self, sess, kind, label, **extra):
        """记录当前步骤；同一活动延续时保留 since，供网页显示已持续时长。"""
        now = util.now_ts()
        current = sess.activity or {}
        same = (current.get("kind") == kind and current.get("label") == label
                and current.get("tool") == extra.get("tool"))
        since = current.get("since") if same and current.get("since") else now
        sess.activity = {"kind": kind, "label": label, "since": since,
                         "updated": now, **extra}

    def _end_turn(self, sess, ts_epoch, clear_api_error=False, mark_turn_end=True):
        """回合结束的公共收尾：turn_duration 与重试耗尽的 API 错误共用。

        两者的区别：正常结束清掉 last_api_error 并推进 last_turn_end_ts；
        错误结束保留错误给网页展示，且不推进回合结束水位——前端据此
        判断“新回复”，不能把一次失败当成新回复。后台异步子代理不随回合结束收敛。"""
        if mark_turn_end:
            sess.last_turn_end_ts = ts_epoch or util.now_ts()
        # 权威结束标记：清掉可能因中断而没有结果的 tool id
        sess.pending_tools.clear()
        # 中断的 Agent 调用不会再有 tool_result：运行中的子代理条目一并收尾，
        # 否则“运行中”计数和脉动圆点会永久残留；异步子代理跨回合运行，
        # 只认 task-notification，不在此清扫
        for sub in sess.subagents:
            if sub.get("state") == "running" and not sub.get("async"):
                sub["state"] = "done"
                self.emit(sess, "subagent_done",
                          {"tid": sub.get("tid"), "state": "done",
                           "type": sub.get("type"),
                           "description": sub.get("description")})
        # active_agents 同步收敛到仍在运行的异步条目：同步残留的 tid
        # 不清掉会让 _set_idle 永不触发、会话永久停在 working
        sess.active_agents.intersection_update(
            sub.get("tid") for sub in sess.subagents
            if sub.get("state") == "running" and sub.get("async"))
        sess.activity = None
        if clear_api_error:
            sess.last_api_error = None
        if not sess.active_agents:
            self._set_idle(sess)

    def _refresh_liveness(self):
        """低频率刷新外部 CLI 存活表，并把状态标到对应 Session。

        进程存活时 working 会话不因长时间没有新转录而 stale；
        托管会话则用常驻进程自己的存活状态兜底。"""
        now = util.now_ts()
        if now - self.last_liveness_scan < config.LIVENESS_SCAN_SECONDS:
            return
        self.last_liveness_scan = now
        try:
            records = liveness.read_cli_sessions()
        except Exception as e:      # 探测失败不能影响扫描
            records = {}
            print(f"[liveness] 读取 CLI 会话注册表失败: {e}", flush=True)
        live_ids = set(records)
        with self.lock:
            # 本服务自己发起的一次性远程任务不在 CLI 注册表里：
            # 长任务（模型思考/工具执行）超过退出宽限时不能被误判 stale
            live_ids.update(self.busy)
            for sid, h in list(self.hosted_by_sid.items()):
                if h.alive():
                    live_ids.add(sid)
            for sess in self.sessions.values():
                alive = sess.id in live_ids
                sess.cli_live = alive
                if alive:
                    sess.seen_live = True
        self.cli_live = records

    def handle_line(self, sess, line):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return
        sess.cwd = obj.get("cwd") or sess.cwd
        if obj.get("gitBranch"):
            sess.git_branch = obj["gitBranch"]
        if obj.get("version"):
            sess.version = obj["version"]
        if obj.get("attributionAgent") and not sess.agent_name:
            sess.agent_name = obj["attributionAgent"]
        ts = obj.get("timestamp")
        ts_epoch = util._parse_iso(ts)
        if ts_epoch:
            if sess.first_ts is None or ts_epoch < sess.first_ts:
                sess.first_ts = ts_epoch
            sess.last_event_ts = max(sess.last_event_ts, ts_epoch)
        elif self.first_scan_done:
            sess.last_event_ts = util.now_ts()
        typ = obj.get("type")

        if typ == "ai-title":
            sess.ai_title = obj.get("aiTitle") or sess.ai_title
            sess.title = sess.custom_title or sess.ai_title or sess.title
            return
        if typ == "custom-title":
            value = obj.get("customTitle")
            if value is not None:
                sess.custom_title = value or None
                sess.title = sess.custom_title or sess.ai_title or sess.title
            return
        if typ == "system":
            subtype = obj.get("subtype")
            if subtype == "turn_duration":
                if obj.get("isSidechain"):
                    return
                sess.saw_turn_duration = True
                self._end_turn(sess, ts_epoch, clear_api_error=True)
            elif subtype == "compact_boundary":
                sess.compacted_at = ts_epoch or util.now_ts()
                self.emit(sess, "context_compacted", {"at": sess.compacted_at})
            elif subtype in ("api_error", "api_retry"):
                # 上游 503/限流时 CLI 只写这些 system 行，没有 assistant 内容；
                # 记录下来让网页能说明“为什么没反应”（重试会持续到 maxRetries）。
                # 文本优先取 error.formatted，比只有 "Connection error." 的
                # error.message 更能说明是 DNS、网关还是服务端故障。
                data = util.api_error_fields(obj)
                sess.last_api_error = {"ts": ts_epoch or util.now_ts(), **data}
                self._set_activity(sess, "retry", "模型服务重试中",
                                   attempt=data.get("retry_attempt"),
                                   max_retries=data.get("max_retries"),
                                   retry_in_ms=data.get("retry_in_ms"))
                # 请求还在退避重试，回合没有结束
                self._set_working(sess)
                self.emit(sess, "api_error", data)
            return

        if typ == "queue-operation":
            # 新版 CLI 把 task-notification 写成队列操作行（content 为字符串）
            # 而非 user 消息；后台异步子代理的完成信号同样在这里
            content = obj.get("content")
            if isinstance(content, str) \
                    and content.lstrip().startswith("<task-notification>"):
                self._on_task_notification(sess, content)
            return

        msg = obj.get("message") or {}
        content = msg.get("content")
        sidechain = bool(obj.get("isSidechain"))

        if typ == "user":
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            kind = classify_user_line(obj, blocks)
            if kind == "meta":
                return
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    self._on_tool_result(sess, b, obj.get("toolUseResult"), sidechain)
            if kind == "system" and any(
                    (b.get("text") or "").lstrip().startswith("<task-notification>")
                    for b in blocks if isinstance(b, dict)):
                note = " ".join(b.get("text", "") for b in blocks
                                if isinstance(b, dict) and b.get("type") == "text")
                self._on_task_notification(sess, note)
            if kind == "user" and not sidechain:
                text = " ".join(b.get("text", "") for b in blocks
                                if isinstance(b, dict) and b.get("type") == "text")
                image_count = sum(isinstance(b, dict) and b.get("type") == "image"
                                  for b in blocks)
                if text or image_count:
                    summary = text or f"[图片 {image_count} 张]"
                    sess.user_msgs += 1
                    sess.last_api_error = None
                    sess.last_input_ts = ts_epoch or util.now_ts()
                    if sess.first_user is None:
                        sess.first_user = clip(summary, 80)
                    sess.last_user = clip(summary)
                    self._set_activity(sess, "model", "等待模型响应")
                    self._set_working(sess)
                    self.emit(sess, "user_message", {"text": sess.last_user})
            elif sidechain or kind in ("tool", "injected", "system", "meta_tool"):
                # 中断标记说明退避重试已经结束，别再显示“正在重试”
                if kind == "system" and any(
                        isinstance(b, dict) and (b.get("text") or "").lstrip().startswith("[Request interrupted")
                        for b in blocks):
                    sess.last_api_error = None
                # 子代理、工具回传和注入内容都说明会话仍在活动
                self._set_working(sess)

        elif typ == "assistant":
            if obj.get("isApiErrorMessage"):
                # 重试耗尽时 CLI 写一条 <synthetic> 的 assistant 错误消息，
                # 之后不会再发 turn_duration。旧逻辑把它当普通回复处理：
                # 清掉错误记录、保持 working 直到 --stale，模型还会被写成
                # <synthetic>。这里按回合终态收尾，并保留错误供网页展示。
                text = _result_text(msg)
                data = util.api_error_fields({"error": obj.get("error")})
                if text:
                    data["text"] = clip(text, 300)
                    data["kind"] = util.classify_api_error(
                        text, data.get("status"))
                if not sidechain:
                    sess.last_api_error = {"ts": ts_epoch or util.now_ts(), **data}
                    self.emit(sess, "api_error", data)
                    self._end_turn(sess, ts_epoch, mark_turn_end=False)
                elif sess.is_subagent:
                    # 子代理转录只读展示，不必向全局发 turn_finished/通知；
                    # 但它的状态也不应永久停在 working
                    sess.last_api_error = {"ts": ts_epoch or util.now_ts(), **data}
                    sess.state = "idle"
                    sess.activity = None
                    sess.pending_tools.clear()
                # 主转录里夹带的 sidechain 错误属于子代理，不影响主会话
                return
            if not sidechain:
                model = msg.get("model")
                # <synthetic> 是错误/占位消息的模型名，不能覆盖真实模型
                if isinstance(model, str) and model and not model.startswith("<synthetic"):
                    sess.model = model
            # 上下文 token 沿用去重时清洗过的数值：类型异常的用量当 0，不让这一行中途抛错
            values = self._count_usage(sess, obj, sidechain, ts_epoch)
            ctx = sum(values) if values else 0
            if ctx > 0 and not sidechain:
                sess.context_tokens = ctx
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text") and not sidechain:
                    sess.last_assistant = clip(b["text"])
                    sess.last_api_error = None   # 重试成功，已有正常输出
                    self._set_activity(sess, "output", "模型输出中")
                    self.emit(sess, "assistant_message", {"text": sess.last_assistant})
                elif b.get("type") == "tool_use":
                    self._on_tool_use(sess, b, sidechain)
            if sidechain:
                # 子代理（sidechain）在跑：即使它本回合 end_turn，主对话仍在等它的结果
                self._set_working(sess)
            elif msg.get("stop_reason") == "end_turn" and not sess.pending_tools:
                # 助手正常收尾。没见过 turn_duration 的会话（托管/SDK 模式的命令行不写它）
                # 以这条消息为准判定回合结束
                sess.last_end_turn_ts = ts_epoch or util.now_ts()
                if not sess.saw_turn_duration:
                    self._set_idle(sess)

    def _count_usage(self, sess, obj, sidechain, ts_epoch=None):
        """按 message.id 去重后累计用量与 assistant 消息数（子代理行单独记）。

        同一消息的多个 content block 行各带一份相同 usage：第一次见到的 id 计一条
        消息，重复 id 只在数值变大时补差值。子代理自身的转录每行都是 sidechain，
        它的用量仍记在 tokens；其 assistant_msgs 维持旧口径（不计）。
        本次应加的数值同时进"本地日期|模型"计数桶（ts_epoch 是行时间戳的秒数）：
        新消息按这一行的日期与模型定桶，重复行沿用这条消息第一次登记的桶；旧缓存
        恢复的记录没有键，它们的差值不进桶（随后的后台重算会补出整份桶）。
        返回清洗后的四通道数值（不可计的行返回 None），上下文 token 沿用同一份数值。
        """
        rec = usage.usage_record(obj)
        if rec is None:
            return None
        mid, values, _ = rec
        side = sidechain and not sess.is_subagent
        counted = 1 if not sidechain else 0    # 只有主对话的消息计 assistant_msgs
        with sess.usage_lock:
            new = sess.usage_seen.is_new(mid)
            key = None
            if new:
                msg = obj.get("message")
                key = usage.bucket_key(ts_epoch, msg.get("model") if isinstance(msg, dict) else None)
            delta = sess.usage_seen.record(mid, values, side, key)
            if not new:
                known = sess.usage_seen.items.get(mid)
                key = usage.UsageSeen.key_of(known) if known else None
            if new:
                sess.assistant_msgs += counted
            target = sess.subagent_tokens if side else sess.tokens
            for i, name in enumerate(usage.CHANNELS):
                target[name] += delta[i]
            usage.bucket_add(sess.usage_buckets, key, delta, counted if new else 0)
        return values

    def _on_tool_use(self, sess, b, sidechain=False):
        name, inp, tid = b.get("name"), b.get("input") or {}, b.get("id")
        sess.tool_uses[name] += 1
        if not sidechain:
            if tid:
                sess.pending_tools.add(tid)
            # 子代理的工具调用不覆盖主链活动：主对话此刻在等子代理结果
            self._set_activity(sess, "tool", f"执行 {name}", tool=name)
        self.emit(sess, "tool_use", {"tool": name, "input": clip(inp, 200)})
        if name in ("Agent", "Task"):
            if tid:
                sess.active_agents.add(tid)
            sub = {"type": inp.get("subagent_type") or "general-purpose",
                   "description": clip(inp.get("description", ""), 120),
                   "prompt": clip(inp.get("prompt", ""), 2000),
                   "model": clip(inp.get("model", ""), 120) if inp.get("model") else "",
                   "ts": util.now_ts(),
                   "tid": tid or "",
                   # 无 tid 无法配对结果，直接视为已完成
                   "state": "running" if tid else "done"}
            sess.subagents.append(sub)
            # 发副本：条目稍后会被 _on_tool_result 原地改 state，
            # 直接引用会让已入队/入 recent 的 start 事件也变成最终状态
            self.emit(sess, "subagent_start", dict(sub))
        elif name == "TaskCreate":
            sess.pending_create[tid] = inp.get("subject", "")
            sess.task_seq += 1
            task_id = str(sess.task_seq)  # Claude Code 任务 id 从 1 递增；若有 tasks 目录会被覆盖校正
            sess.tasks[task_id] = {"id": task_id, "subject": inp.get("subject", ""),
                                   "description": inp.get("description", ""), "status": "pending"}
            self.emit(sess, "task_created", sess.tasks[task_id])
        elif name == "TaskUpdate":
            task = sess.tasks.get(str(inp.get("taskId")))
            if task is not None:
                for k in ("status", "subject", "description"):
                    if k in inp:
                        task[k] = inp[k]
                if task["status"] == "deleted":
                    sess.tasks.pop(task["id"], None)
                self.emit(sess, "task_updated", {"id": task["id"], "status": inp.get("status"),
                                                 "subject": task["subject"]})

    def _on_tool_result(self, sess, b, tur=None, sidechain=False):
        tid = b.get("tool_use_id")
        # 后台异步 Agent 的 tool_result 只是"已启动"确认（行级 toolUseResult.isAsync），
        # 真正的完成信号是后续 task-notification；期间保持 running 和 working
        async_launch = isinstance(tur, dict) and bool(
            tur.get("isAsync") or tur.get("status") == "async_launched")
        entry = next((s for s in sess.subagents
                      if s.get("tid") == tid and s.get("state") == "running"), None)
        # 同步 Agent 的结果回传才解除 working；异步启动确认不算结束
        if not (async_launch and entry is not None):
            sess.active_agents.discard(tid)
        sess.pending_tools.discard(tid)
        if not sidechain:
            # 工具结果回传后 CLI 会发起下一次模型请求；这是长回合里
            # “看起来没动静”最常见的空窗期
            self._set_activity(sess, "model", "等待模型响应")
        if b.get("is_error"):
            self.emit(sess, "tool_error", {"tool_use_id": tid,
                                           "error": clip(b.get("content", ""), 200)})
        if entry is not None:
            # 异步 Agent 的回执文本里有 agentId，记住它才能把卡片链到子代理转录
            agent_match = AGENT_ID_RE.search(_result_text(b))
            if agent_match:
                entry["agent_id"] = agent_match.group(1)
            if async_launch:
                entry["async"] = True
            else:
                entry["state"] = "error" if b.get("is_error") else "done"
                self.emit(sess, "subagent_done",
                          {"tid": tid, "state": entry["state"],
                           "type": entry.get("type"),
                           "description": entry.get("description")})

    def _on_task_notification(self, sess, text):
        """后台异步 Agent 的完成通知：按 tool-use-id 配对收尾对应条目。"""
        m = TASK_TOOL_USE_ID_RE.search(text)
        if not m:
            return
        tid = m.group(1)
        sess.active_agents.discard(tid)
        sess.pending_tools.discard(tid)
        self._set_activity(sess, "model", "后台任务已结束，等待模型响应")
        for sub in sess.subagents:
            if sub.get("tid") == tid and sub.get("state") == "running":
                sub["state"] = "done"
                self.emit(sess, "subagent_done",
                          {"tid": tid, "state": "done",
                           "type": sub.get("type"),
                           "description": sub.get("description")})
                break

    # ---------- 轮询文件 ----------
    def _scan_cache_obj(self):
        """延迟初始化扫描缓存，避免不扫描文件的测试读写真实缓存。"""
        if self.scan_cache is None:
            self.scan_cache = ScanCache(config.CLAUDE_DIR / "claude-sessions" / "scan-cache.json")
            self.scan_cache_entries = self.scan_cache.load()
            if self.scan_cache.error:
                print(f"[scan-cache] {self.scan_cache.error}", flush=True)
            else:
                print(f"[scan-cache] 已加载 {len(self.scan_cache_entries)} 个会话状态", flush=True)
        return self.scan_cache_entries

    def _archive_cleaned_transcripts(self):
        """转录文件已经不在（Claude 默认 30 天后清理）的缓存条目：把用量桶并进历史文件后
        从缓存里摘掉，汇总数字留在 /usage 里。并入失败时条目留着，下次启动再并。

        只在首轮扫描结束后做一次：这时在线会话都已登记，被清理的会话能按与它们相同的
        规则归并项目（子目录里的会话归到祖先项目），清理前后落在同一行。
        项目目录本身都不在的（盘没挂上、目录被整体挪走）不算清理——文件回来后会被
        重新扫描，并进历史就重复了；这类条目既不并也不留，随下次落盘自然丢掉。
        """
        if self._usage_archive_checked:
            return
        self._usage_archive_checked = True
        dead = {}
        for key, entry in (self.scan_cache_entries or {}).items():
            try:
                Path(key).stat()
            except FileNotFoundError:
                if Path(key).parent.exists():
                    dead[key] = entry
            except (OSError, ValueError):
                pass          # 暂时读不了（路径过长/无权限）：不当成已清理
        if not dead:
            return
        if self._archive_dead_usage(dead):
            for key in dead:
                self.scan_cache_entries.pop(key, None)
            self.cache_dirty = True
        else:
            self._unarchived_usage.update(dead)

    @staticmethod
    def _read_tail(path, offset):
        """读取 offset 之前的最后 4 KiB，用于校验缓存前缀未被重写。"""
        if offset <= 0:
            return b""
        start = max(0, offset - config.SCAN_TAIL_SAMPLE_BYTES)
        try:
            with open(path, "rb") as f:
                f.seek(start)
                return f.read(offset - start)
        except OSError:
            return None

    @staticmethod
    def _new_session(sid, path, parent_id, is_subagent):
        sess = Session(sid, path)
        sess.is_subagent = is_subagent
        sess.parent_id = parent_id
        return sess

    def _restore_or_new(self, path, sid, parent_id, is_subagent, size):
        """命中有效缓存时恢复累计状态；否则返回全新的 Session。"""
        entry = (self.scan_cache_entries or {}).get(str(path))
        if entry and size >= entry["offset"]:
            tail = self._read_tail(path, entry["offset"])
            if tail is not None \
                    and hashlib.sha256(tail).hexdigest() == entry.get("tail_sha256"):
                try:
                    buf = base64.b64decode(entry.get("buf", ""), validate=True)
                except (ValueError, TypeError):
                    return self._new_session(sid, path, parent_id, is_subagent)
                sess = self._new_session(sid, path, parent_id, is_subagent)
                sess.restore_cache(entry.get("session"))
                sess.offset = entry["offset"]
                sess.buf = buf
                sess.tail_sample = tail
                return sess
        return self._new_session(sid, path, parent_id, is_subagent)

    def _scan_path(self, path, sid, parent_id, is_subagent):
        """同一路径由 scan_lock 串行化整个读取-提交过程（轮询线程与
        ensure_subagent 的 HTTP 线程可能并发扫同一文件）。"""
        key = str(path)
        with self.scan_locks_guard:
            scan_lock = self.scan_locks.setdefault(key, threading.Lock())
        with scan_lock:
            self._scan_path_locked(path, sid, parent_id, is_subagent)

    def _scan_path_locked(self, path, sid, parent_id, is_subagent):
        """增量读取单个转录文件；缓存命中时只解析新增字节。

        调用方持有该路径的 scan_lock；stat、读取文件和缓存尾部校验都在
        mon.lock 外执行，只有注册、截断判定和 offset 提交持锁。
        """
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            return
        with self.lock:
            sess = self.sessions.get(key)
        if sess is None:
            entry = (self.scan_cache_entries or {}).get(key)
            if entry and size < entry["offset"]:
                # 缓存比当前文件还长（截断，常见于清空文件）：丢弃缓存并标记落盘
                sess = self._new_session(sid, path, parent_id, is_subagent)
                with self.lock:
                    self.sessions[key] = sess
                    self.emit(sess, "session_discovered", {"path": str(path)})
                    self.cache_dirty = True
            else:
                # 缓存命中校验（尾部读取）是磁盘 I/O：在锁外构造 Session
                sess = self._restore_or_new(path, sid, parent_id, is_subagent, size)
                with self.lock:
                    self.sessions[key] = sess
                    self.emit(sess, "session_discovered", {"path": str(path)})
                if sess.usage_v != config.USAGE_VERSION:
                    # 旧缓存条目的用量是按行累计的虚高值：只重算缓存 offset 之前的部分，
                    # 之后的新行已由新口径解析；截断分支走不到这里（新会话直接是新版本）
                    self._schedule_usage_recount(sess, entry["offset"])
        with self.lock:
            if size < sess.offset:
                # 文件被截断/重写：丢弃全部派生状态，避免二次累计
                sess = self.sessions[key] = self._new_session(
                    sid, path, parent_id, is_subagent)
                self.cache_dirty = True
            # buf 里可能还有上一轮因行数预算未解析的整行：文件没有增长时也要继续消化
            unchanged = size == sess.offset and not sess.buf
            offset = sess.offset
            buffered = len(sess.buf)
        if unchanged:
            # 父转录没有新增：子代理目录按节奏看一次
            self._follow_agent_usage(sess, path, force=False)
            return
        if buffered >= config.SCAN_MAX_BYTES_PER_TICK and b"\n" in sess.buf:
            # 积压的完整行已经够下一轮解析的量：先消化缓冲，暂不读新字节，
            # 否则“读得多、解析得少”会让 buf 无限增长。含未完成长行时仍要继续读。
            chunk = b""
        else:
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    # 只读有限字节：超大转录首次回填时，未读部分留在文件里，
                    # 不会滞留在内存或写进扫描缓存
                    chunk = f.read(config.SCAN_MAX_BYTES_PER_TICK)
            except OSError:
                # 文件在 stat 与 open 之间被删除/轮转：跳过本次，下轮重试
                return
        with self.lock:
            # scan_lock 已保证同路径串行：sess 不会被并发重置。
            # offset 表示"已读到的文件位置"，buf 里是尚未解析的整行/半行；
            # 预算只限制解析量，不改变读取位置，下一轮从 buf 继续。
            data = sess.buf + chunk
            parts = data.split(b"\n")
            tail = parts.pop()                  # 最后一段可能是半行
            budget = config.SCAN_MAX_LINES_PER_TICK
            if len(parts) > budget:
                rest = b"\n".join(parts[budget:])
                if tail:
                    rest = rest + b"\n" + tail if rest else tail
                elif rest:
                    # 原文件以换行结尾：保留行尾换行，否则下一轮会把最后一行
                    # 当成没有结束的半行，永远留在 buf 里
                    rest += b"\n"
                lines = parts[:budget]
                pending_buf = rest
            else:
                lines = parts
                pending_buf = tail
            # 解析前快照：若别的线程此刻落盘扫描缓存，必须写入旧状态与旧 offset，
            # 否则重启后会从已推进的 offset 开始、丢掉尚在解析中的行
            sess.scan_baseline = {
                "offset": sess.offset,
                "buf": sess.buf,
                "tail_sample": sess.tail_sample,
                "session": sess.cache_state(),
            }
            self.cache_dirty = True
        # 解析在锁外进行：超大转录首次回填时不会长时间占住 mon.lock，
        # 网页请求与审批仍能及时读到（略旧但完整的）累计状态。
        # 单行异常必须隔离：否则该行会让整个文件每轮从同一位置反复回放，
        # 已应用的状态被重复累计
        for ln in lines:
            if not ln.strip():
                continue
            try:
                self.handle_line(sess, ln.decode("utf-8", "replace"))
            except Exception as e:
                print(f"[scan] 解析转录行失败 ({path}:{offset}): {e}", flush=True)
        with self.lock:
            sess.offset = offset + len(chunk)
            sess.buf = pending_buf
            if chunk:
                if len(chunk) >= config.SCAN_TAIL_SAMPLE_BYTES:
                    sess.tail_sample = chunk[-config.SCAN_TAIL_SAMPLE_BYTES:]
                else:
                    sess.tail_sample = (sess.tail_sample + chunk)[-config.SCAN_TAIL_SAMPLE_BYTES:]
            sess.scan_baseline = None
            self.cache_dirty = True
        # 父转录本轮有新增：子代理转录跟读一次
        self._follow_agent_usage(sess, path, force=True)

    def scan_once(self, include_subagents=None):
        self._scan_cache_obj()
        root = config.CLAUDE_DIR / "projects"
        if not root.exists():
            # 转录目录暂时不可用时也要刷新 CLI 存活状态（否则会一直沿用旧值）
            self._refresh_liveness()
            return
        if include_subagents is None:
            include_subagents = self.scan_subagents
        paths = list(root.glob("*/*.jsonl"))
        if include_subagents:
            # 子代理转录：projects/<proj>/<parent-sid>/subagents/agent-*.jsonl
            paths.extend(root.glob("*/*/subagents/agent-*.jsonl"))
        for path in paths:
            is_subagent = path.parent.name == "subagents"
            if is_subagent:
                parent_id = path.parent.parent.name
                stem = path.stem
                suffix = stem[6:] if stem.startswith("agent-") else stem
                sid = f"{parent_id}::agent-{suffix}"
            else:
                parent_id, sid = None, path.stem
            self._scan_path(path, sid, parent_id, is_subagent)
        self._archive_cleaned_transcripts()
        self._prune_turn_ledger()
        if self._merge_task_dirs():
            self.cache_dirty = True
        self._refresh_liveness()
        self.maybe_save_cache(force=not self.first_scan_done)

    def scan_subagents_once(self, force=False):
        """显式请求子代理时一次性加载；默认轮询不会走到这里。"""
        self._scan_cache_obj()
        with self.subagent_scan_lock:
            now = util.now_ts()
            if not force and now - self.subagents_loaded_at < 5:
                return
            root = config.CLAUDE_DIR / "projects"
            if root.exists():
                for path in root.glob("*/*/subagents/agent-*.jsonl"):
                    parent_id = path.parent.parent.name
                    stem = path.stem
                    suffix = stem[6:] if stem.startswith("agent-") else stem
                    self._scan_path(path, f"{parent_id}::agent-{suffix}", parent_id, True)
            self.subagents_loaded_at = util.now_ts()
            self.maybe_save_cache(force=True)

    def ensure_subagent(self, sid):
        """按 id 懒加载单个子代理转录，供 /sessions/<parent::agent-x> 使用。"""
        if "::agent-" not in sid:
            return False
        parent_id, suffix = sid.split("::agent-", 1)
        if not parent_id or not suffix or parent_id in (".", "..") \
                or suffix in (".", "..") or "/" in parent_id or "\\" in parent_id \
                or "/" in suffix or "\\" in suffix:
            return False
        self._scan_cache_obj()
        with self.lock:
            parent = self.by_sid(parent_id)
        candidates = []
        if parent:
            candidates.append(parent.path.parent / parent_id / "subagents"
                              / f"agent-{suffix}.jsonl")
        else:
            try:
                for proj in (config.CLAUDE_DIR / "projects").iterdir():
                    fp = proj / parent_id / "subagents" / f"agent-{suffix}.jsonl"
                    if fp.is_file():
                        candidates.append(fp)
            except OSError:
                pass
        for path in candidates:
            if path.is_file():
                self._scan_path(path, sid, parent_id, True)
        self.maybe_save_cache()
        with self.lock:
            return self.by_sid(sid) is not None

    def subagent_ids(self, sess):
        """列出父会话的子代理 id；只读目录，不需要解析子代理内容。"""
        ids = set()
        sub_dir = sess.path.parent / sess.id / "subagents"
        try:
            for fp in sub_dir.glob("agent-*.jsonl"):
                stem = fp.stem
                suffix = stem[6:] if stem.startswith("agent-") else stem
                ids.add(f"{sess.id}::agent-{suffix}")
        except OSError:
            pass
        with self.lock:
            ids.update(s.id for s in self.sessions.values() if s.parent_id == sess.id)
        return sorted(ids)

    def maybe_save_cache(self, force=False):
        if not self.cache_dirty or self.scan_cache is None:
            return
        interval = (config.SCAN_CACHE_SAVE_SUBAGENTS_SECONDS if self.scan_subagents
                    else config.SCAN_CACHE_SAVE_SECONDS)
        if not force and util.now_ts() - self.last_cache_save < interval:
            return
        self.save_scan_cache()

    def save_scan_cache(self):
        if self.scan_cache is None:
            return
        with self.lock:
            entries = {}
            for key, sess in self.sessions.items():
                # 默认只缓存主会话，避免开启全量扫描时反复写数 MB 子代理状态
                if sess.is_subagent and not self.scan_subagents:
                    continue
                if sess.usage_v != config.USAGE_VERSION:
                    # 旧版本的会话：重算完成前不推进 offset，沿用磁盘上的旧条目；
                    # 中途退出下次仍从干净的旧条目重来，不会留下"版本已标记但数字没校正"
                    previous = (self.scan_cache_entries or {}).get(key)
                    if previous:
                        entries[key] = previous
                    continue
                baseline = sess.scan_baseline
                if baseline is not None:
                    # 解析进行中：缓存写到解析前的状态，重启后重新应用这批行
                    if len(baseline["buf"]) > config.SCAN_CACHE_BUF_LIMIT:
                        previous = (self.scan_cache_entries or {}).get(key)
                        if previous:
                            entries[key] = previous
                        continue
                    entries[key] = {
                        "offset": baseline["offset"],
                        "tail_sha256": hashlib.sha256(baseline["tail_sample"]).hexdigest(),
                        "buf": base64.b64encode(baseline["buf"]).decode("ascii"),
                        "session": baseline["session"],
                    }
                    continue
                if len(sess.buf) > config.SCAN_CACHE_BUF_LIMIT:
                    # 超长未完成行（常见于大 base64 图片）不写缓存：
                    # 保留上一版条目，下轮继续解析；避免反复编码几十 MB
                    previous = (self.scan_cache_entries or {}).get(key)
                    if previous:
                        entries[key] = previous
                    continue
                entries[key] = {
                    "offset": sess.offset,
                    "tail_sha256": hashlib.sha256(sess.tail_sample).hexdigest(),
                    "buf": base64.b64encode(sess.buf).decode("ascii"),
                    "session": sess.cache_state(),
                }
            # 转录已清理、但用量还没并进历史的条目照原样留着，下次启动再并
            entries.update(self._unarchived_usage)
            self.cache_dirty = False
            self.last_cache_save = util.now_ts()
        try:
            self.scan_cache.save(entries)
            self.scan_cache_entries = self.scan_cache.files
        except (OSError, TypeError, ValueError) as e:
            self.cache_dirty = True
            print(f"[scan-cache] 保存失败: {e}", flush=True)

    # ---------- 旧缓存条目的用量重算 ----------
    def _schedule_usage_recount(self, sess, limit):
        """登记重算任务：基线是恢复那一刻、尚未解析任何新行的用量快照。"""
        with sess.usage_lock:
            base = {"tokens": dict(sess.tokens),
                    "subagent_tokens": dict(sess.subagent_tokens),
                    "assistant_msgs": sess.assistant_msgs,
                    "usage_buckets": {k: list(v) for k, v in sess.usage_buckets.items()}}
            # 登记到应用之间不淘汰：跨缓存边界的消息要留给 merge_tail 拆分
            sess.usage_seen.hold = True
        job = (sess, sess.path, limit, base)
        if self.usage_recount_inline:
            self._run_usage_recount(job)
            return
        self.usage_recount_queue.put(job)
        self._start_usage_recount_thread()

    def _start_usage_recount_thread(self):
        """第一次登记时才启动；线程闲置退出后再有登记时重新启动。"""
        with self.usage_recount_thread_lock:
            thread = self.usage_recount_thread
            if thread is not None and thread.is_alive():
                return
            self.usage_recount_thread = threading.Thread(
                target=self._usage_recount_worker, daemon=True, name="usage-recount")
            self.usage_recount_thread.start()

    def _usage_recount_worker(self):
        """按登记顺序逐个处理，旧缓存重算与子代理转录首读共用。队列连续
        USAGE_RECOUNT_IDLE_SECONDS 秒为空才退出（首轮扫描会跨多个轮次登记任务，
        不能一空就退）；退出前报告本次运行校正的会话数与首读的子代理转录份数。"""
        idle_since = None
        while True:
            try:
                job = self.usage_recount_queue.get(
                    timeout=min(1.0, config.USAGE_RECOUNT_IDLE_SECONDS))
            except queue.Empty:
                if self.shutdown_event.is_set():
                    break
                now = time.monotonic()       # 空闲计时用单调时钟，不受 now_ts 替换影响
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= config.USAGE_RECOUNT_IDLE_SECONDS:
                    break
                continue
            idle_since = None
            is_agent = job[:1] == ("agent",)
            try:
                if is_agent:
                    self._run_agent_backfill(job)
                else:
                    self._run_usage_recount(job)
            except Exception as e:
                where = job[2] if is_agent else job[1]
                print(f"[usage] 重算失败 ({where}): {e.__class__.__name__}: {e}", flush=True)
            finally:
                self.usage_recount_queue.task_done()
        if self.usage_recounted:
            print(f"[usage] 已校正 {self.usage_recounted} 个旧会话的用量", flush=True)
        if self.agent_usage_scanned:
            print(f"[usage] 已统计 {self.agent_usage_scanned} 份子代理转录的用量", flush=True)

    def _run_usage_recount(self, job):
        """重算缓存 offset 之前的文件前缀并并回会话；服务关闭时中止、不改动会话。

        读失败且文件还在时重试（最多 USAGE_RECOUNT_ATTEMPTS 次、间隔
        USAGE_RECOUNT_RETRY_SECONDS）；被中止立即停。
        """
        sess, path, limit, base = job
        attempts = max(1, config.USAGE_RECOUNT_ATTEMPTS)
        for attempt in range(attempts):
            result = usage.recount(path, limit, is_subagent=sess.is_subagent,
                                   should_stop=self.shutdown_event.is_set,
                                   pause=self.shutdown_event.wait)
            if result is not None and result is not usage.RECOUNT_ABORTED:
                break
            # 文件已不存在或重试耗尽：放弃校正，交给 _apply_usage_recount 推进版本
            if result is usage.RECOUNT_ABORTED or attempt + 1 >= attempts \
                    or not path.exists():
                break
            self.shutdown_event.wait(config.USAGE_RECOUNT_RETRY_SECONDS)
        return self._apply_usage_recount(job, result)

    def _apply_usage_recount(self, job, result):
        """把重算结果并回会话；返回是否实际校正了数字。"""
        sess, path, limit, base = job
        key = str(path)
        if result is usage.RECOUNT_ABORTED:
            # 服务关闭：不改动会话，缓存仍是旧条目，下次启动重来
            return False
        with self.lock:
            # 截断重置会把会话换成新对象：旧任务的结果丢弃
            if self.sessions.get(key) is not sess:
                return False
            if sess.usage_v == config.USAGE_VERSION:
                # 同一个对象已是新版本（重复应用）：登记时置的 hold 没有用处了，放开
                with sess.usage_lock:
                    sess.usage_seen.hold = False
                    sess.usage_seen.trim()
                return False
            if result is None:
                # 读取失败（文件已删除/无权限/重试耗尽）：放弃校正但推进版本，
                # 避免该条目的缓存被永久冻结
                sess.usage_v = config.USAGE_VERSION
                with sess.usage_lock:
                    sess.usage_seen.hold = False
                    sess.usage_seen.trim()
                self.cache_dirty = True
                return False
            with sess.usage_lock:
                # 桶与数字同一个口径：新桶 = 重算桶 + (当前桶 - 基线桶) - 跨边界消息在
                # 轮询线程那一侧的桶计入量（那条消息的前半在重算范围里、后半已被轮询
                # 线程当成新消息计过）。carried_buckets 读的是 merge_tail 之前的
                # usage_seen 记录，必须先算
                carried_b = usage.carried_buckets(sess.usage_seen, result["tail"])
                merged_buckets = {}
                for source, sign in ((usage.buckets_from_list(result.get("buckets")), 1),
                                     (sess.usage_buckets, 1),
                                     (base.get("usage_buckets"), -1),
                                     (carried_b, -1)):
                    for key, vals in source.items():
                        bucket = merged_buckets.setdefault(key, [0, 0, 0, 0, 0])
                        for i in range(5):
                            bucket[i] += sign * vals[i]
                # 裁到不小于 0，全 0 的键丢掉
                merged_buckets = {key: [v if v > 0 else 0 for v in vals]
                                  for key, vals in merged_buckets.items() if any(vals)}
                carried, msgs = sess.usage_seen.merge_tail(result["tail"])
                for i, name in enumerate(usage.CHANNELS):
                    sess.tokens[name] = max(0, result["tokens"][name]
                                            + sess.tokens[name] - base["tokens"][name]
                                            - carried["tokens"][i])
                    sess.subagent_tokens[name] = max(0, result["subagent_tokens"][name]
                                                     + sess.subagent_tokens[name]
                                                     - base["subagent_tokens"][name]
                                                     - carried["subagent_tokens"][i])
                sess.assistant_msgs = max(0, result["assistant_msgs"]
                                          + sess.assistant_msgs - base["assistant_msgs"] - msgs)
                sess.usage_buckets = merged_buckets
                sess.usage_seen.hold = False
                sess.usage_seen.trim()
            sess.usage_v = config.USAGE_VERSION
            self.usage_recounted += 1
            self.cache_dirty = True
            return True

    # ---------- 独立子代理转录的用量 ----------
    def _follow_agent_usage(self, sess, path, force):
        """按节奏看一次父会话的子代理目录（_scan_agent_usage）。

        只对主会话做；非强制时 working 的父会话每轮看、其余每
        AGENT_USAGE_SCAN_SECONDS 看一次。调用方持有父转录的 scan_lock。
        """
        if sess.is_subagent:
            return
        now = util.now_ts()
        if not force and now - sess.agent_checked_at < config.AGENT_USAGE_SCAN_SECONDS \
                and sess.state != "working":
            return
        if self._scan_agent_usage(sess, path):
            self.cache_dirty = True
        if sess.agent_more:
            sess.agent_checked_at = 0.0     # 本轮的读取额度用完：下一轮接着读
        else:
            sess.agent_checked_at = now

    def _scan_agent_usage(self, sess, path):
        """看一次子代理目录，跟读各份子代理转录的用量；返回落盘状态有没有变化。

        目录里新出现的文件登记后台首读（已登记的不重复）；已有状态的文件从 pos
        增量读；比 offset 短的按截断处理、丢掉状态重读；目录里没了的丢掉状态。
        上一版落盘的状态没有桶（has_buckets 为假）时登记一次整份重读补出桶。
        目录枚举在锁外；状态改写与增量解析都在 sess.usage_lock 内。每轮的增量读取
        有总量上限（AGENT_USAGE_TICK_BYTES），读满即止并把 agent_more 置真。
        """
        sess.agent_more = False
        sub_dir = path.parent / sess.id / "subagents"
        try:
            # Windows 上 DirEntry.stat() 的文件大小来自目录枚举本身，不必逐个 stat
            files = sorted((entry.name, entry.stat().st_size)
                           for entry in os.scandir(sub_dir)
                           if entry.name.startswith("agent-") and entry.name.endswith(".jsonl"))
        except FileNotFoundError:
            files = []            # 没有子代理目录，或整个目录已被删掉
        except OSError:
            return False          # 暂时读不了的目录：状态不动，下次再看
        changed = False
        schedule = []
        reread = []               # 没有桶的旧状态：(文件名, 待替换的旧对象)
        budget = config.AGENT_USAGE_TICK_BYTES     # 本轮还能读多少字节
        with sess.usage_lock:
            present = {name for name, _ in files}
            for name in set(sess.agent_usage) | set(sess.agent_pending):
                if name not in present:
                    # 目录里没了的文件（含已登记未完成的）：丢掉状态
                    sess.agent_usage.pop(name, None)
                    sess.agent_pending.discard(name)
                    changed = True
            for name, size in files:
                au = sess.agent_usage.get(name)
                if au is None:
                    if name not in sess.agent_pending:
                        schedule.append(name)          # 新出现的文件
                    continue
                if not au.has_buckets:
                    # 上一版落盘的状态只有 6 个数、没有桶：整份重读一次补出桶
                    # （带着待替换的旧对象）。排在截断与增量读取之前：重读会换掉整份状态
                    if name not in sess.agent_pending:
                        reread.append((name, au))
                    continue
                if size < au.offset:
                    # 被截断：丢掉状态，重新从头读
                    del sess.agent_usage[name]
                    schedule.append(name)
                    changed = True
                    continue
                if size < au.pos:
                    au.pos = au.offset     # 在未封口消息之内变短：从 offset 重读
                if size > au.pos:
                    if budget <= 0:
                        # 本轮额度用完：余下的下一轮接着读（agent_checked_at 保持 0）
                        sess.agent_more = True
                        break
                    # 增量解析在 usage_lock 内进行：落盘快照读不到封口一半的状态。
                    # 先喂给副本、读完再整体替换：读失败时原状态不动
                    trial = au.copy()
                    step = config.AGENT_USAGE_CHUNK_BYTES
                    while True:
                        end = usage.scan_usage_lines(
                            sub_dir / name, trial.pos, trial.feed,
                            limit=min(size, trial.pos + step))
                        # 窗口里没有完整行（单行比窗口还长）：放大窗口再读，
                        # 直到有进展或读到文件末尾，不能永远停在同一个位置
                        if end is None or end is usage.RECOUNT_ABORTED \
                                or end != au.pos or end >= size or step >= size:
                            break
                        step *= 8
                    if end is None or end is usage.RECOUNT_ABORTED or end == au.pos:
                        continue
                    budget -= end - au.pos
                    trial.pos = end
                    sess.agent_usage[name] = trial
                    changed = True
        # 首读与补桶的重读要在 usage_lock 外登记：inline 模式下应用结果时会再进 mon.lock
        for name in schedule:
            self._schedule_agent_backfill(sess, sub_dir / name, name)
        for name, old in reread:
            self._schedule_agent_backfill(sess, sub_dir / name, name, old)
        return changed

    def _schedule_agent_backfill(self, sess, path, name, old=None):
        """登记一份子代理转录的首读：名字进 agent_pending，由后台线程从头读完。

        old 是要被替换掉的旧状态（没有桶、等着整份重读的那份）；首读时为 None。
        """
        with sess.usage_lock:
            sess.agent_pending.add(name)
        job = ("agent", sess, path, name, old)
        if self.usage_recount_inline:
            self._run_agent_backfill(job)
            return
        self.usage_recount_queue.put(job)
        self._start_usage_recount_thread()

    def _run_agent_backfill(self, job):
        """从头读完一份子代理转录并并回父会话（首读，或给没有桶的旧状态补桶）。

        读失败或服务关闭时名字留在 agent_pending：不再重试、只记一行日志
        （持续报错的文件不该每轮刷屏），重启后会重来。返回是否已并回。
        """
        _, sess, path, name, old = job
        au = usage.AgentUsage()
        result = usage.scan_usage_lines(path, 0, au.feed,
                                        should_stop=self.shutdown_event.is_set,
                                        pause=self.shutdown_event.wait)
        if result is None:
            print(f"[usage] 子代理用量统计失败 ({path})", flush=True)
            return False
        if result is usage.RECOUNT_ABORTED:
            return False
        au.pos = result
        return self._apply_agent_backfill(job, au)

    def _apply_agent_backfill(self, job, state):
        """把首读结果写回父会话；父会话被截断重置换过对象、或文件已不在
        登记里（目录里没了）时丢弃结果。

        给旧状态补桶的重读（old 不为 None）要求那份旧对象还在原位：登记之后它已被
        增量更新换掉时，重读的结果基于更早的内容，丢弃；下一次看目录时它仍没有桶，
        会再排一次。
        """
        _, sess, path, name, old = job
        with self.lock:
            if self.sessions.get(str(sess.path)) is not sess:
                return False
            with sess.usage_lock:
                if name not in sess.agent_pending:
                    return False
                if old is not None and sess.agent_usage.get(name) is not old:
                    sess.agent_pending.discard(name)
                    return False
                sess.agent_usage[name] = state
                sess.agent_pending.discard(name)
            self.agent_usage_scanned += 1
            self.cache_dirty = True
        return True

    # ---------- 用量汇总与清理后的历史 ----------
    def _usage_history_path(self):
        return config.CLAUDE_DIR / "claude-sessions" / "usage-history.json"

    def _load_usage_history(self):
        """已并入历史的转录路径、汇总行与项目根：
        {"merged": set, "rows": dict, "projects": set[str]}。

        rows 的键是 (日期, 模型, 项目)，值是 [input, output, cache_read, cache_creation,
        messages]；projects 是并入过的会话的项目根（没有这个键的旧文件按空集读，下次
        写入补上）。文件不存在或损坏时返回空的；加载成功后留在内存里。
        """
        if self._usage_history is not None:
            return self._usage_history
        merged, rows, projects = set(), {}, set()
        try:
            data = json.loads(self._usage_history_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("version") == 1:
            paths = data.get("merged")
            if isinstance(paths, list):
                merged = {p for p in paths if isinstance(p, str) and p}
            known = data.get("projects")
            if isinstance(known, list):
                projects = {p for p in known if isinstance(p, str) and p}
            items = data.get("rows")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, list) or len(item) != 8 \
                            or not all(isinstance(v, str) for v in item[:3]) \
                            or not all(usage._is_count(v) and v >= 0 for v in item[3:]):
                        continue
                    row = rows.setdefault(tuple(item[:3]), [0, 0, 0, 0, 0])
                    for i in range(5):
                        row[i] += item[3 + i]
        history = {"merged": merged, "rows": rows, "projects": projects}
        if data is not None:
            self._usage_history = history
        return history

    def _archive_dead_usage(self, dead):
        """把转录已被清理的缓存条目的用量桶并进历史文件；返回是否已经记下。

        dead 是 {转录路径: 缓存条目}。子代理会话自己的条目只记路径、不并桶（它的用量
        已经在父会话的子代理转录里）；其余条目并进主转录的桶、名下子代理转录的桶与
        未封口的那条消息。历史文件记着已并入的路径，同一条只并一次；原子写入，失败
        只记一行日志、不抛出（条目留在缓存里，下次启动再并）。

        项目归并与在线会话同一套规则，但参与归并的是在线会话、本批全部条目与历史里
        记下的项目根（文件的 projects），整批只算一次映射：祖先与子目录里的会话一起
        被清理，或祖先早先被清理，子目录会话才认得出该归到哪一行。
        """
        history = self._load_usage_history()
        merged = set(history["merged"])
        rows = {k: list(v) for k, v in history["rows"].items()}
        known = set(history["projects"])
        fresh = []
        for key, entry in dead.items():
            if key not in merged and isinstance(entry, dict):
                merged.add(key)
                fresh.append((key, entry))
        if not fresh:
            return True

        def root_of(entry):
            """条目所属会话的项目根；子代理会话自己的条目与没有 cwd 的不算。"""
            state = entry.get("session")
            cwd = state.get("cwd") if isinstance(state, dict) else None
            return util.project_root(cwd) if isinstance(cwd, str) and cwd else None

        for key, entry in fresh:
            if Path(key).parent.name != "subagents":
                root = root_of(entry)
                if root:
                    known.add(root)
        pmap = {}
        if known:
            with self.lock:
                pmap = self.project_map(known)
        for key, entry in fresh:
            if Path(key).parent.name == "subagents":
                continue
            state = entry.get("session")
            if not isinstance(state, dict):
                continue
            root = root_of(entry)
            project = pmap.get(root) if root else None
            project = str(project or root or Path(key).parent.name)
            pairs = list(usage.buckets_from_list(state.get("usage_buckets")).items())
            for au in usage.AgentUsage.from_list(state.get("agent_usage")).values():
                pairs.extend(au.buckets.items())
                pending = au.pending_row()
                if pending is not None:
                    pairs.append(pending)
            for bucket_key, vals in pairs:
                day, _, model = bucket_key.partition("|")
                row = rows.setdefault((day or "?", model, project), [0, 0, 0, 0, 0])
                for i in range(5):
                    row[i] += vals[i]
        payload = {"version": 1, "merged": sorted(merged), "projects": sorted(known),
                   "rows": [[*key, *vals] for key, vals in sorted(rows.items())]}
        path = self._usage_history_path()
        temp = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp = tempfile.mkstemp(prefix="usage-history-", suffix=".tmp", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        except OSError as e:
            print(f"[usage] 用量历史保存失败: {e}", flush=True)
            return False
        finally:
            if temp and os.path.exists(temp):
                try:
                    os.unlink(temp)
                except OSError:
                    pass
        self._usage_history = {"merged": merged, "rows": rows, "projects": known}
        return True

    def usage_report(self, days=None):
        """按天、模型、项目汇总用量，结构见接口文档；days 是 1–365 的整数或 None（全部）。

        主会话各取自己的桶加名下子代理转录的桶与未封口的那条消息（子代理会话自己的
        用量已在父会话里，不重复取），再加上被清理的转录留在历史文件里的行。
        持有 mon.lock 时只取项目映射与会话清单，逐个会话在它自己的 usage_lock 内取数。
        """
        if days is not None:
            days = max(1, min(365, int(days)))
            now = util.now_ts()
            today = usage.local_day(now)
            since = usage.local_day(now - (days - 1) * 86400)
        else:
            today, since = usage.local_day(util.now_ts()), None
        tables = {"day": {}, "model": {}, "project": {}}

        def add(name_kind, name, vals):
            row = tables[name_kind].setdefault(
                name, {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "messages": 0})
            for i, channel in enumerate(usage.CHANNELS):
                row[channel] += vals[i]
            row["messages"] += vals[4]

        def in_range(day):
            # 有范围时只算最近 N 天（含今天）；日期未知的行不计
            return since is None or (day != "?" and day >= since)

        pending = 0
        first_day = None        # 全部数据里最早的一天（不受 days 范围影响）
        with self.lock:
            pmap = self.project_map()
            targets = []
            for sess in self.sessions.values():
                if sess.is_subagent:
                    continue
                project = self.project_of(sess, pmap) or util.project_root(sess.cwd) \
                    or sess.path.parent.name
                targets.append((sess, str(project)))
        for sess, project in targets:
            with sess.usage_lock:
                rows = list(sess.usage_buckets.items())
                migrating = sess.usage_v != config.USAGE_VERSION or bool(sess.agent_pending)
                for au in sess.agent_usage.values():
                    rows.extend(au.buckets.items())
                    open_row = au.pending_row()      # 未封口的那条消息：不在桶里，单独取
                    if open_row is not None:
                        rows.append(open_row)
                    migrating = migrating or not au.has_buckets
            if migrating:
                pending += 1
            for key, vals in rows:
                day, _, model = key.partition("|")
                day = day or "?"
                if day != "?" and (first_day is None or day < first_day):
                    first_day = day
                if in_range(day):
                    add("day", day, vals)
                    add("model", model, vals)
                    add("project", project, vals)
        for (day, model, project), vals in self._load_usage_history()["rows"].items():
            if day != "?" and (first_day is None or day < first_day):
                first_day = day
            if in_range(day):
                add("day", day, vals)
                add("model", model, vals)
                add("project", project, vals)

        def by_input(item):     # 按输入量降序，同量按名称，保证稳定
            return (-item[1]["input"], item[0])

        return {
            "today": today, "first_day": first_day, "pending": pending,
            "days": [{"day": name, **row} for name, row in sorted(tables["day"].items())],
            "models": [{"model": name, **row}
                       for name, row in sorted(tables["model"].items(), key=by_input)],
            "projects": [{"project": name, **row}
                         for name, row in sorted(tables["project"].items(), key=by_input)],
        }

    def _merge_task_dirs(self):
        """~/.claude/tasks/<sid>/*.json 若存在，以它为准校正任务列表。

        任务文件读取在 mon.lock 外执行；提交前确认 Session 未被扫描线程
        截断重置，被替换的条目本轮跳过。
        """
        troot = config.CLAUDE_DIR / "tasks"
        if not troot.exists():
            return False
        with self.lock:
            snapshot = [(key, sess, troot / sess.id)
                        for key, sess in self.sessions.items()
                        if not sess.is_subagent]
        changed = False
        for key, sess, d in snapshot:
            if not d.is_dir():
                continue
            tasks = {}
            for fp in sorted(d.glob("*.json")):
                try:
                    t = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(t, dict) and "id" in t:
                    tasks[str(t["id"])] = {"id": str(t["id"]), "subject": t.get("subject", ""),
                                           "description": t.get("description", ""),
                                           "status": t.get("status", "pending")}
            with self.lock:
                if self.sessions.get(key) is not sess:
                    continue
                # 目录存在但文件被清空时也要清掉旧任务；目录不存在时保留转录推断结果
                if tasks != sess.tasks:
                    sess.tasks = tasks
                    changed = True
        return changed

    def run(self, interval):
        while not self.shutdown_event.is_set():
            try:
                self.scan_once()
            except Exception as e:
                print(f"[scan] 错误: {e}")
            if not self.first_scan_done:
                self.first_scan_done = True
                print(f"[monitor] 初次扫描完成，发现 {len(self.sessions)} 个会话")
            # 推迟睡眠每 15 秒评估一次；开关切换时 set_keep_awake 会立即评估
            if util.now_ts() - self.last_awake_check >= 15:
                self.last_awake_check = util.now_ts()
                self._apply_keep_awake()
            # 孤儿进程每 60 秒采样一次后代树（退出时 ppid 可能已断链）
            if util.now_ts() - self.last_orphan_sample >= 60:
                self.last_orphan_sample = util.now_ts()
                self.orphans.sample(self.hosted)
            self.shutdown_event.wait(interval)
        self.maybe_save_cache(force=True)
        # 服务退出：解除推迟睡眠（进程退出本身也会失效，这里尽早恢复正常）
        if self.awake_held:
            try:
                system.set_keep_awake(False)
                self.awake_held = False
            except (OSError, system.SystemInfoUnavailable):
                pass
