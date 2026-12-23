"""Monitor：会话注册表、轮询扫描、远程消息/队列、审批协调与事件分发。

以文件路径为键管理 Session；Hosted 常驻进程、HTTP 层都以它为协调中枢。
可替换依赖（config 常量、system 电源操作、util.now_ts 时钟）一律模块属性访问。
"""
import base64
import hashlib
import hmac
import json
import math
import os
import queue
import secrets
import shlex
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import weakref
from collections import Counter, OrderedDict, deque
from pathlib import Path

from scan_cache import ScanCache
from session_preferences import (_atomic_json_dump, APPROVAL_MODES, ApprovalPreferences,
                                 CCSwitchProjectPreferences, EFFORT_LEVELS, EffortPreferences,
                                 ModelPreferences, ProfilePreferences, ProjectStars,
                                 SessionMetadata, UNSET, default_model, effort_args,
                                 model_args, validate_effort, validate_model,
                                 validate_profile_name)
from cc_switch import CCSwitch, SwitchError, list_profiles

from . import backfill, cc_launch, config, liveness, secret_processes, system, usage, usage_history, util
from .secret_browser import browser_event
from .secret_display import mask_text
from .secret_pending import PendingSecrets
from .secret_rewrite import rewrite_file
from .secret_rules import SecretRules
from .util import clip, message_content, message_summary, message_text, _arg_present
from .session import Session
from .transcript import (AGENT_ID_RE, classify_user_line, TASK_TOOL_USE_ID_RE,
                         _result_text)
from .hosted import Hosted
from .orphans import OrphanWatcher
from .prompts import PromptTemplates
from .turn_ledger import TurnLedger


def _mask_clip(value, limit=300):
    """展示文本：先按完整原文打码再裁剪，跨裁剪边界的候选不会只剩半段。"""
    if isinstance(value, str):
        return clip(mask_text(value), limit)
    return clip(value, limit)


def _mask_value(value):
    return mask_text(value) if isinstance(value, str) else value


def _norm_path(value):
    try:
        return os.path.normcase(os.path.normpath(str(value)))
    except (TypeError, ValueError):
        return str(value)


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
        self.shutdown_event = threading.Event()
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
        self.scan_locks = weakref.WeakValueDictionary()  # 持有者与等待者都释放后自动回收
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
        self.remote_queues = {}    # sid -> deque[(job, text, model, profile)]，非托管一次性消息排队
        self.new_cwd_busy = set()  # 尚未取得 session id 的新会话目录
        self.hosted = {}           # hosted_id -> Hosted（服务托管的常驻进程）
        self.hosted_by_sid = {}    # session id -> Hosted
        # 不同 cwd 的配置锁彼此独立，执行者的独占权必须按 sid 预约。
        self.starting_sids = set()
        self.changing_approvals = set()
        self.history_lock = threading.RLock()
        self.replay = threading.local()   # 只静音当前扫描线程，不能吞掉并发的实时事件
        self.secret_rules = SecretRules()
        # 归 mon.lock，仅存内存。已确认的归属不随同路径转录换代迁移。
        self.secret_path_roots = {}          # 命中转录路径 -> 已确认的项目根集合
        self.secret_unassigned_paths = {}    # 主转录路径 -> 归属待确认的命中转录路径集合
        self.secret_pending = PendingSecrets()
        self.secret_exit = secret_processes.ExitEvidence()
        self.secret_rewriting = set()    # 归 mon.lock，与托管/一次性任务预约互斥
        self.secret_writer_epochs = {}   # 归 mon.lock；只为有待处理命中的会话保留
        self.secret_observed_writers = {}  # 单个脱敏线程持有，仅保存与退出证据配对的身份
        self.secret_worker = None
        self.secret_started_ns = time.time_ns()
        self.secret_work_at = 0.0
        self.missing_since = {}
        self.last_lazy_prune = 0.0
        self.last_scan_success = None
        self.scan_thread = None
        self.maintenance_wakeup = threading.Event()
        # 手动「重新加载会话」请求：归 self.lock；首轮扫描完成前只保持 pending
        self.reload_pending = False
        # 正在执行的托管回合登记表：服务被杀后重启，表里残留的就是"没跑完"的回合
        self.turn_ledger = TurnLedger(config.CLAUDE_DIR / "claude-sessions" / "hosted-turns.json")
        self.resume_attempts = {}  # sid -> [续跑时刻…]：限流用，内存态、不跨重启
        if self.turn_ledger.error:
            util.safe_log(f"[hosted] {self.turn_ledger.error}", flush=True)
        else:
            unfinished = len(self.turn_ledger.all())
            if unfinished:
                util.safe_log(f"[hosted] 上次运行有 {unfinished} 个托管回合没跑完", flush=True)
        self.preferences = ModelPreferences(config.CLAUDE_DIR / "claude-sessions" / "preferences.json")
        self.profiles = ProfilePreferences(
            config.CLAUDE_DIR / "claude-sessions" / "profile-preferences.json")
        self.project_cc = CCSwitchProjectPreferences(
            config.CLAUDE_DIR / "claude-sessions" / "cc-switch-projects.json")
        self.approvals = ApprovalPreferences(config.CLAUDE_DIR / "claude-sessions" / "approvals.json")
        self.efforts = EffortPreferences(config.CLAUDE_DIR / "claude-sessions" / "efforts.json")
        self.metadata = SessionMetadata(config.CLAUDE_DIR / "claude-sessions" / "session-metadata.json")
        self.project_stars = ProjectStars(config.CLAUDE_DIR / "claude-sessions" / "project-stars.json")
        self.prompts = PromptTemplates(
            config.CLAUDE_DIR / "claude-sessions" / "prompt-templates.json")
        self.cc_switch = CCSwitch(config.CLAUDE_DIR)
        try:
            cc_launch.sweep_stale_settings()
        except Exception:
            pass
        # 子代理转录默认不扫描；需要时通过 --scan-subagents 或 include_subagents=1 加载
        self.scan_subagents = False
        self.subagent_scan_lock = threading.Lock()
        self.subagents_loaded_at = 0.0
        # 扫描缓存延迟初始化：只调用 handle_line 的测试不会读写真实缓存文件
        self.scan_cache = None
        self.scan_cache_entries = {}
        self.cache_dirty = False
        self.last_cache_save = 0.0
        # 冷回填的子进程池：按需启动，只处理需要整份重读的静音历史
        self.backfill_pool = backfill.BackfillPool()
        self.remote_started_at = None    # 本批并行回填的开始时刻；一批结束打一行日志
        self.remote_finished = 0
        # 轮询线程开始运行的时刻（单调时钟）；None 表示还没开始，子代理首读不交给子进程
        self.started_monotonic = None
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
        # 定时睡眠：内存态 threading.Timer，服务重启不恢复
        self.sleep_timer_lock = threading.Lock()
        self.sleep_timer = None
        self.sleep_timer_deadline = None
        # 干活时推迟睡眠：仅跟随 working 状态持有，进程退出自动失效；
        # 开关本身持久化，默认关
        self.power_lock = threading.Lock()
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
            return isinstance(data, dict) and data.get("keep_awake") is True
        except (OSError, ValueError):
            return False

    def set_keep_awake(self, enabled):
        """开关「有会话工作时阻止系统自动睡眠」；唤醒轮询线程重新评估。"""
        if enabled and not system.keep_awake_supported():
            return 400, {"error": "当前平台不支持推迟睡眠"}
        with self.power_lock:
            self.keep_awake = bool(enabled)
            try:
                _atomic_json_dump(self._keep_awake_pref_path(), {"keep_awake": self.keep_awake}, "power-")
            except OSError as e:
                util.safe_log(f"[system] 保存推迟睡眠开关失败: {e}")
            # Win32 的执行状态属于调用线程；HTTP 线程只能通知，不直接设置或解除。
            self.maintenance_wakeup.set()
            return 200, {"keep_awake": self.keep_awake, "awake_held": self.awake_held}

    def _keep_awake_needed(self):
        if not self.keep_awake:
            return False
        with self.lock:
            return any((s.state == "working" or s.active_agents) and s.last_event_ts
                       and not s._is_stale(self.stale_after) for s in self.unique_sessions())

    def _apply_keep_awake(self):
        needed = self._keep_awake_needed()
        if needed == self.awake_held:
            return
        try:
            system.set_keep_awake(needed)
            self.awake_held = needed
            util.safe_log(f"[system] 推迟睡眠 {'开启（有会话工作中）' if needed else '解除'}", flush=True)
        except (OSError, system.SystemInfoUnavailable) as e:
            util.safe_log(f"[system] 推迟睡眠设置失败: {e}", flush=True)

    def with_metadata(self, summary):
        """仅装饰公开投影，不修改 Session/title/扫描缓存。"""
        if summary is not None:
            summary.update(self.metadata.get(summary["id"]))
            # 别名是唯一自由文本字段：进浏览器前按展示口径打码
            if isinstance(summary.get("alias"), str):
                summary["alias"] = mask_text(summary["alias"])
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
            util.safe_log(f"[system] 定时睡眠执行失败：{e}", flush=True)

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

    @staticmethod
    def _project_storage_dir(path):
        """转录所属的 projects/<目录>；子代理转录向上找到父会话目录。"""
        if path.parent.name == "subagents":
            return path.parent.parent.parent
        return path.parent

    @staticmethod
    def _is_subdir_drift(old_cwd, new_cwd):
        """新 cwd 是否是项目内切子目录造成的漂移；进入 worktree 属于合法切目录。"""
        if not old_cwd or not util.path_is_within(new_cwd, old_cwd):
            return False
        if util.project_root(new_cwd) != new_cwd and util.project_root(old_cwd) == old_cwd:
            return False
        return True

    @staticmethod
    def _cwd_anchor(path, cwd):
        """cwd 落在项目存储目录对应路径的子目录里时，返回那个项目根目录。"""
        if not isinstance(cwd, str) or not cwd:
            return None
        folder = Monitor._project_storage_dir(path).name
        if (not folder or util.project_slug_matches(cwd, folder)
                or util.project_root(cwd) != cwd):
            return None
        try:
            current = Path(cwd)
        except (TypeError, ValueError):
            return None
        if not current.is_absolute():
            return None
        for parent in current.parents:
            try:
                if (util.project_slug_matches(str(parent), folder)
                        and parent.is_dir()):
                    return str(parent)
            except OSError:
                continue
        return None

    def _repair_drifted_cwd(self):
        """把代理 cd 到项目子目录造成的 cwd 漂移锚回项目根目录。

        只处理能由转录所属 projects/<目录名> 反推出项目根（当前 cwd 的祖先里
        slug 与存储目录名相同且存在的目录）的会话；旧目录已不存在的真实迁移
        仍交给后续的迁移逻辑。
        """
        with self.lock:
            sessions = list(self.sessions.items())
        plans = []
        for key, sess in sessions:
            if not sess.cwd:
                continue
            anchored = self._cwd_anchor(sess.path, sess.cwd)
            if anchored and anchored != sess.cwd:
                plans.append((key, sess, sess.cwd, anchored))
        if not plans:
            return
        changed = 0
        with self.lock:
            for key, sess, old_cwd, new_cwd in plans:
                if self.sessions.get(key) is not sess or sess.cwd != old_cwd:
                    continue
                sess.cwd = new_cwd
                changed += 1
                if not sess.is_subagent:
                    self._assign_waiting_secret_paths_locked(key, new_cwd)
            if changed:
                self.cache_dirty = True

    def _apply_cwd_migrations(self):
        """把已迁移目录的历史会话 cwd 对齐到项目存储目录对应的新路径。

        先修复代理切子目录造成的 cwd 漂移，再处理真实迁移。

        旧转录里的每一行仍写着搬迁前的 cwd。同一 Claude 项目存储目录下若已
        有会话的 cwd 与该目录名对应且路径存在，说明项目目录已迁移；旧 cwd
        不再存在时把会话归到新路径。旧路径仍存在、候选不唯一或目录不匹配时
        保持原样。
        """
        self._repair_drifted_cwd()
        with self.lock:
            sessions = list(self.sessions.items())
        targets = {}    # 项目存储目录名 -> {规范化 cwd: 原始 cwd}
        for _, sess in sessions:
            cwd = sess.cwd
            if not cwd:
                continue
            folder = self._project_storage_dir(sess.path).name
            if not util.project_slug_matches(cwd, folder):
                continue
            try:
                if not os.path.isdir(cwd):
                    continue
            except OSError:
                continue
            targets.setdefault(folder, {})[os.path.normcase(os.path.normpath(cwd))] = cwd
        plans = []
        for key, sess in sessions:
            cwd = sess.cwd
            if not cwd:
                continue
            folder = self._project_storage_dir(sess.path).name
            choices = targets.get(folder)
            if not choices or len(choices) != 1:
                continue
            if util.project_slug_matches(cwd, folder):
                continue
            try:
                if os.path.isdir(cwd):
                    continue
            except OSError:
                pass
            plans.append((key, sess, cwd, next(iter(choices.values()))))
        if not plans:
            return
        migrated = 0
        with self.lock:
            for key, sess, old_cwd, new_cwd in plans:
                if self.sessions.get(key) is not sess or sess.cwd != old_cwd:
                    continue
                sess.cwd = new_cwd
                migrated += 1
                if not sess.is_subagent:
                    self._assign_waiting_secret_paths_locked(key, new_cwd)
            if migrated:
                self.cache_dirty = True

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
        by_norm = {}
        for cwd, n in norm.items():
            by_norm.setdefault(n, cwd)

        def root_of(cwd):
            n = norm[cwd]
            # 沿 "/" 从短到长检查祖先键（等价于原来的逐个比较取最短祖先）
            idx = n.find("/")
            while idx != -1:
                match = by_norm.get(n[:idx])
                if match is not None and match != cwd:
                    return match
                idx = n.find("/", idx + 1)
            return cwd

        return {c: root_of(c) for c in cwds}

    def project_root_for(self, cwd):
        """在锁内取项目映射快照并解析 cwd 的项目根，避免无锁读取会话表。"""
        if not cwd or not isinstance(cwd, str):
            return ""
        with self.lock:
            pmap = self.project_map()
        return cc_launch.project_root_from_roots(
            cc_launch.normalized_project_map(pmap), cwd)

    def project_roots(self):
        """当前会话表的归一化项目根映射；请求循环与启动解析复用一次。"""
        with self.lock:
            pmap = self.project_map()
        return cc_launch.normalized_project_map(pmap)

    def project_of(self, sess, pmap):
        return pmap.get(util.project_root(sess.cwd))

    def secret_projects_locked(self, pmap) -> set[str]:
        """按实际父转录归并新命中；调用方持有 mon.lock，不读盘。"""
        # 父文件被剪枝后，只按原生路径组件找仍可见的祖先项目；POSIX 的大小写
        # 和反斜杠不能折叠，否则会把历史标记误归给别的项目。
        projects = set()
        normalized = None
        for root in {root for roots in self.secret_path_roots.values() for root in roots}:
            if project := pmap.get(root):
                projects.add(project)
                continue
            if normalized is None:
                normalized = {}
                for cwd, project in pmap.items():
                    normalized.setdefault(os.path.normcase(os.path.normpath(cwd)), project)
            path = os.path.normcase(os.path.normpath(root))
            project = None
            while path:
                project = normalized.get(path, project)
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent
            if project:
                projects.add(project)
        return projects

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

    def _project_default_model(self, cwd, roots=None):
        """项目默认模型（会话列表页设置）；不读 profile 默认（由启动 patch 决定）。"""
        if not cwd:
            return None
        record = self.project_cc.get(cc_launch.project_root_cwd(self, cwd, roots=roots))
        if isinstance(record, dict):
            return record.get("model")
        return None

    def send_message(self, sid, text, force=False, model=UNSET, images=None,
                     expected_hosted_id=UNSET):
        try:
            content = message_content(text, images)
        except ValueError as e:
            return 400, {"error": str(e)}
        # 子代理默认懒加载；这里补加载以保留“只读、拒绝发送”的 400 语义
        self.ensure_subagent(sid)
        with self.lock:
            if sid in self.secret_rewriting:
                return 409, {"error": "会话正在脱敏，请稍后重试"}
            if sid in self.starting_sids or sid in self.changing_approvals:
                return 409, {"error": "托管或审批模式正在变更，请稍后重试"}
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
            return self._send_message_locked(sid, content, force, model, expected_hosted_id)

    def _send_message_locked(self, sid, text, force=False, model=UNSET,
                             expected_hosted_id=UNSET):
        """给会话发消息；model 是该会话后续发送的模型覆盖。"""
        try:
            selected = validate_model(self.preferences.get(sid) if model is UNSET else model)
        except ValueError as e:
            return 400, {"error": str(e)}
        with self.lock:
            if sid in self.secret_rewriting:
                return 409, {"error": "会话正在脱敏，请稍后重试"}
            if sid in self.starting_sids or sid in self.changing_approvals:
                return 409, {"error": "托管或审批模式正在变更，请稍后重试"}
            h = self.hosted_by_sid.get(sid)
            if expected_hosted_id is not UNSET:
                actual = h.hid if h and h.alive() else None
                if actual != expected_hosted_id:
                    return 409, {"error": "托管状态已变化，请刷新确认后再发送"}
        if h and h.needs_rehost and h.status != "exited":
            return 409, {"error": "项目 cc-switch 配置已更改；请退出托管后重新托管以加载新配置"}
        with self.lock:
            sess = self.by_sid(sid)
        cwd = (h.cwd if h and h.status != "exited" else None) or (sess.cwd if sess else None)
        roots = self.project_roots() if cwd else {}
        # 生效模型：会话偏好（或显式值）→ 项目默认模型；profile 默认由启动 patch / 托管进程补
        effective = (selected if selected is not None
                     else self._project_default_model(cwd, roots=roots))
        if h and ((expected_hosted_id is not UNSET and expected_hosted_id is not None)
                  or (h.status != "exited" and (h.alive() or h.control_failed or h.stopping))):
            try:
                if model is not UNSET:
                    self.preferences.set(sid, selected)
                return h.send(text, effective)
            except ValueError as e:
                return 500, {"error": str(e)}
        if not sess:
            return 404, {"error": "session not found"}
        if not sess.cwd or not os.path.isdir(sess.cwd):
            return 400, {"error": f"session cwd unavailable: {sess.cwd}"}
        try:
            if model is not UNSET:
                self.preferences.set(sid, selected)
        except ValueError as e:
            return 500, {"error": str(e)}
        effective = (selected if selected is not None
                     else self._project_default_model(sess.cwd, roots=roots))
        profile = cc_launch.effective_profile(self, sid, sess.cwd, roots=roots)
        job = self._new_job(sid, text, effective)
        with self.lock:
            queued = sid in self.busy
            # 在占用 busy 的同一临界区复核：检查目录/保存偏好期间可能已启动托管。
            owner = self.hosted_by_sid.get(sid)
            if sid in self.secret_rewriting:
                error, code = "会话正在脱敏，请稍后重试", 409
            elif sid in self.starting_sids or (owner and owner.status != "exited"):
                error, code = "托管状态已变化，请刷新确认后再发送", 409
            elif queued and len(self.remote_queues.get(sid, ())) >= config.REMOTE_QUEUE_LIMIT:
                error, code = "remote message queue is full", 429
            elif not queued and sess.summary(self.stale_after)["state"] == "working" and not force:
                error, code = "session is working; retry when idle, or pass force=true", 409
            else:
                error = None
            if error:
                self._terminal_job_locked(job, "failed", error=error)
            elif queued:
                self.remote_queues.setdefault(sid, deque()).append(
                    (job, text, effective, profile))
            else:
                self.busy.add(sid)
                if sid in self.secret_writer_epochs:
                    self.secret_writer_epochs[sid] += 1
                job["status"] = "running"
            status = job["status"]
        self.queue_changed(sid)
        if error:
            return code, {"error": error}
        if not queued:
            threading.Thread(target=self._run_job,
                             args=(sess, job, text, effective, profile),
                             daemon=True).start()
        return 202, {"job_id": job["id"], "status": status, "text": mask_text(message_text(text))}

    def _run_job(self, sess, job, text, selected_model=None, profile=None):
        # 一个线程顺序消费这一批，出错也不能把后面的消息永久留在队列里。
        while True:
            settings_path = None
            try:
                self.emit(sess, "remote_message_sent", {"job": job["id"], "text": job["text"]})
                patch = cc_launch.profile_patch(self, profile)
                cmd = [self.claude_bin, "-p", f"--resume={sess.id}", "--output-format", "json"]
                if patch is not None:
                    clean_args, settings_path = cc_launch.prepare_profile_launch(
                        self.claude_args, patch)
                    launch_model = cc_launch.launch_model(selected_model, patch, clean_args)
                    cmd += model_args(clean_args, launch_model)
                    cmd += ["--settings", str(settings_path)]
                else:
                    cmd += model_args(self.claude_args, selected_model)
                util.safe_log(f"[msg] job {job['id']} 会话 {sess.id} 开始")
                if settings_path is not None:
                    self._exec(job, cmd, sess.cwd, text, settings_path=settings_path)
                else:
                    self._exec(job, cmd, sess.cwd, text)
            except SwitchError as exc:
                cc_launch.remove_temp_settings(settings_path)
                with self.lock:
                    self._terminal_job_locked(job, "failed", error=exc.message)
            except Exception as exc:
                cc_launch.remove_temp_settings(settings_path)
                with self.lock:
                    self._terminal_job_locked(job, "failed", error=str(exc))
            finally:
                with self.lock:
                    if job.get("finished_at") is not None:
                        self._register_terminal_locked(job)  # 兼容替换 _exec 的本地执行器
                    completed = self._job_public(job)
                    pending = self.remote_queues.get(sess.id)
                    next_item = pending.popleft() if pending else None
                    if not pending:
                        self.remote_queues.pop(sess.id, None)
                    if next_item:
                        next_item[0]["status"] = "running"
                    else:
                        self.busy.discard(sess.id)
            try:
                util.safe_log(f"[msg] job {completed['id']} {completed['status']}")
                self.emit(sess, "remote_message_done", {
                    "job": completed["id"], "status": completed["status"], "error": completed["error"],
                    "result": clip(completed["result"] or "", 300)})
                self.queue_changed(sess.id)
            except Exception as exc:
                util.safe_log(f"[msg] 任务通知失败: {exc}")
            if not next_item:
                return
            if len(next_item) >= 4:
                job, text, selected_model, profile = next_item
            else:
                job, text, selected_model = next_item
                profile = None

    def _exec(self, job, cmd, cwd, text, settings_path=None):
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
            # 一次性进程结束（含超时/异常）必须删掉临时 settings，不能残留凭据
            cc_launch.remove_temp_settings(settings_path)
            with self.lock:
                self._terminal_job_locked(job, "failed" if error else "done",
                                          result=result, result_session_id=result_sid, error=error,
                                          session=job["session"] or result_sid)
                sid = job["session"]
            self.queue_changed(sid)

    def new_session(self, cwd, text, model=UNSET, images=None, profile=UNSET):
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
        explicit_profile = None
        if profile is not UNSET and profile is not None:
            try:
                explicit_profile = validate_profile_name(profile)
            except ValueError as e:
                return 400, {"error": str(e)}
            try:
                available = list_profiles(self.cc_switch.profile_dir)
            except Exception:
                available = []
            if explicit_profile not in available:
                return 400, {"error": "所选 profile 不存在或不可用"}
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
            threading.Thread(target=self._run_new_job,
                             args=(cwd, job, content, selected, key,
                                   explicit_profile, selected), daemon=True).start()
        return 202, {"job_id": job["id"], "status": "running", "text": mask_text(message_text(content))}

    def _run_new_job(self, cwd, job, text, selected_model=None, cwd_key=None,
                     explicit_profile=None, explicit_model=None):
        settings_path = None
        try:
            roots = self.project_roots()
            launch_profile = cc_launch.effective_profile(
                self, None, cwd, roots=roots,
                override=explicit_profile if explicit_profile is not None else UNSET)
            patch = cc_launch.profile_patch(self, launch_profile)
            resolved_model = (explicit_model if explicit_model is not None
                              else cc_launch.effective_model(self, None, cwd, roots=roots))
            launch = cc_launch.launch_model(resolved_model, patch, self.claude_args)
            cmd = [self.claude_bin, "-p", "--output-format", "json"]
            if patch is not None:
                clean_args, settings_path = cc_launch.prepare_profile_launch(
                    self.claude_args, patch)
                cmd += model_args(clean_args, launch)
                cmd += ["--settings", str(settings_path)]
            else:
                cmd += model_args(self.claude_args, launch)
            util.safe_log(f"[msg] job {job['id']} 新会话 (cwd={cwd}) 开始")
            if settings_path is not None:
                self._exec(job, cmd, cwd, text, settings_path=settings_path)
            else:
                self._exec(job, cmd, cwd, text)
            sid = job.get("result_session_id")
            if sid:
                if explicit_model is not None:
                    try:
                        self.preferences.bind(sid, explicit_model)
                    except ValueError as e:
                        with self.lock:
                            job["preference_error"] = str(e)
                if explicit_profile is not None:
                    try:
                        self.profiles.bind(sid, explicit_profile)
                    except ValueError as e:
                        with self.lock:
                            job["preference_error"] = str(e)
            util.safe_log(f"[msg] job {job['id']} {job['status']} 新会话={sid}"
                  + (f": {job['error']}" if job["error"] else ""), flush=True)
        except SwitchError as exc:
            cc_launch.remove_temp_settings(settings_path)
            with self.lock:
                self._terminal_job_locked(job, "failed", error=exc.message)
        except Exception as exc:
            cc_launch.remove_temp_settings(settings_path)
            with self.lock:
                self._terminal_job_locked(job, "failed", error=str(exc))
        finally:
            if cwd_key:
                with self.lock:
                    self.new_cwd_busy.discard(cwd_key)

    def _new_job(self, sid, text, selected_model=None, owner=None):
        job = {"id": secrets.token_hex(6), "session": sid, "status": "queued",
               "started_at": util.now_ts(), "finished_at": None,
               # 作业摘要会进网页事件、/jobs 与中断横幅：在 200 字裁剪之前打码
               "text": clip(mask_text(message_summary(text)), 200),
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
        out = {k: v for k, v in job.items() if not k.startswith("_")}
        # 结果与错误是模型/进程输出，可能夹带密钥；对外副本统一打码
        for key in ("result", "error"):
            if isinstance(out.get(key), str):
                out[key] = mask_text(out[key])
        return out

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
        error = job["error"]
        if isinstance(error, str):
            error = mask_text(error)
        return {"id": job["id"], "status": job["status"], "text": job["text"],
                "requested_model": job["requested_model"], "created_at": job["started_at"],
                "finished_at": job["finished_at"], "error": error,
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
                     approval=None, effort=UNSET, images=None, resume_source=None,
                     profile=UNSET):
        try:
            content = message_content(text, images)
        except ValueError as e:
            return 400, {"error": str(e)}
        if resume_id is not None and (not isinstance(resume_id, str) or not resume_id):
            return 400, {"error": "resume_id 必须是非空字符串"}
        if resume_id:
            self.ensure_subagent(resume_id)
            with self.lock:
                sess = self.by_sid(resume_id)
                if not sess:
                    return 404, {"error": "session not found"}
                if sess.is_subagent:
                    return 400, {"error": "子代理会话只读，不能托管"}
                if resume_id in self.secret_rewriting:
                    return 409, {"error": "会话正在脱敏，请稍后重试"}
                if resume_id in self.starting_sids or resume_id in self.busy:
                    return 409, {"error": "会话正在启动托管或执行一次性消息"}
                if self.approvals.error:
                    return 503, {"error": self.approvals.error}
                saved = self.approvals.get(resume_id, None)
                if resume_id in self.changing_approvals or (
                        approval in APPROVAL_MODES and saved is not None and approval != saved):
                    return 409, {"error": "审批模式已变化，请刷新确认后再托管"}
                if resume_source and (not self.interrupted_info(sess) or not self.turn_ledger.discard(
                        resume_id, expected=resume_source["rec"])):
                    return 409, {"error": "中断记录已变化，请刷新后重试"}
                self.starting_sids.add(resume_id)
                if resume_id in self.secret_writer_epochs:
                    self.secret_writer_epochs[resume_id] += 1
                cwd = cwd or sess.cwd
        started = False
        try:
            if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
                return 400, {"error": f"cwd unavailable: {cwd}"}
            with self.cc_switch.operation(cwd):
                code, result = self._host_session_locked(cwd, resume_id, content, force, model,
                                                         approval, effort, resume_source=resume_source,
                                                         profile=profile)
                started = code == 202
                return code, result
        finally:
            if resume_id:
                with self.lock:
                    if resume_source and not started:
                        self.turn_ledger.restore_if_absent(resume_id, resume_source["rec"])
                    self.starting_sids.discard(resume_id)

    def _host_session_locked(self, cwd, resume_id, text, force=False, model=UNSET,
                             approval=None, effort=UNSET, resume_source=None,
                             profile=UNSET):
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
        requested_profile = None
        if profile is not UNSET:
            try:
                requested_profile = self._validated_profile(profile)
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
        if profile is not UNSET and resume_id:
            if self.profiles.error or self.preferences.error:
                return 500, {"error": self.profiles.error or self.preferences.error}
            try:
                self._apply_session_config(resume_id, requested_profile, model)
            except ValueError as e:
                return 500, {"error": str(e)}
        elif model is not UNSET and resume_id:
            try:
                self.preferences.set(resume_id, selected)
            except ValueError as e:
                return 500, {"error": str(e)}
        if effort is not UNSET and resume_id:
            try:
                self.efforts.set(resume_id, selected_effort)
            except ValueError as e:
                return 500, {"error": str(e)}
        if resume_id and model is UNSET:
            # profile 变化可能清空了会话模型覆盖：重新读取实际生效的会话偏好
            selected = self.preferences.get(resume_id)
        if profile is not UNSET:
            session_override = requested_profile
        elif resume_id:
            session_override = self.profiles.get(resume_id)
        else:
            session_override = None
        override = (requested_profile
                    if profile is not UNSET and requested_profile is not None else UNSET)
        roots = self.project_roots()
        launch_profile = cc_launch.effective_profile(
            self, resume_id, cwd, override=override, roots=roots)
        try:
            patch = cc_launch.profile_patch(self, launch_profile)
        except SwitchError as e:
            return e.code, {"error": e.message}
        if resume_id:
            resolved_model = cc_launch.effective_model(self, resume_id, cwd, roots=roots)
        else:
            resolved_model = (selected if selected is not None
                              else cc_launch.effective_model(self, None, cwd, roots=roots))
        launch_model = cc_launch.launch_model(resolved_model, patch, self.claude_args)
        profile_default_model = cc_launch.patch_default_model(patch)
        profile_effort = cc_launch.patch_effort(patch)
        h = Hosted(self, cwd, resume_id, selected,
                   approval=approval or (self.approvals.get(resume_id) if resume_id else "full"),
                   effort=selected_effort, resume_source=resume_source,
                   profile=launch_profile, selected_profile=session_override,
                   profile_default_model=profile_default_model,
                   profile_effort=profile_effort, launch_model=launch_model)
        try:
            if patch is not None:
                code, resp = h.start(text, profile_patch=patch)
            else:
                code, resp = h.start(text)
        except SwitchError as e:
            return e.code, {"error": e.message}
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
        util.safe_log(f"[hosted] {h.hid} 启动 (cwd={cwd}, resume={resume_id or '新会话'})", flush=True)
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
        if ((self.scan_thread and not self.first_scan_done) or sess.backfilling or sess.scan_baseline
                or sess.id in self.starting_sids or sess.id in self.busy):
            return None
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
            self.turn_ledger.discard(sess.id, expected=rec)
            return None
        prompt = rec.get("prompt")
        # 旧记录可能是打码前写入的：横幅展示前统一再打一次码
        if isinstance(prompt, str):
            prompt = mask_text(prompt)
        return {"started_at": rec["started_at"], "prompt": prompt,
                "approval": rec["approval"],
                "effort": rec["effort"], "model": rec["model"]}

    def resume_interrupted(self, sid, started_at=UNSET):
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
            if sid in self.secret_rewriting:
                return 409, {"error": "会话正在脱敏，请稍后重试"}
            rec = self.turn_ledger.get(sid)
            if (not rec or not self.interrupted_info(sess)
                    or (started_at is not UNSET and rec["started_at"] != started_at)):
                return 409, {"error": "该会话没有被中断的托管回合"}
            now = util.now_ts()
            recent = [t for t in self.resume_attempts.get(sid, [])
                      if now - t < RESUME_WINDOW_SECONDS]
            if len(recent) >= RESUME_MAX_ATTEMPTS:
                return 429, {"error": f"{RESUME_WINDOW_SECONDS // 60} 分钟内最多续跑 "
                                      f"{RESUME_MAX_ATTEMPTS} 次，稍后再试"}
            self.resume_attempts[sid] = recent + [now]
            # 等到 host_session 成功预约此 sid 时再按身份销账。
            # 审批档优先用会话保存的；没保存过就沿用被打断那一轮实际在用的——
            # 回落成默认的"全部允许"等于悄悄放宽权限
            approval = self.approvals.get(sid, None)
            if approval is None and rec.get("approval") in APPROVAL_MODES:
                approval = rec["approval"]
        cwd = rec["cwd"]
        if sess.cwd:
            cwd = self._cwd_anchor(sess.path, cwd) or cwd
        code, resp = self.host_session(cwd, sid, RESUME_PROMPT, force=True,
                                       approval=approval, resume_source={"sid": sid, "rec": rec})
        if code == 202 and approval is not None and self.approvals.get(sid, None) is None:
            # 审批档来自登记而不是偏好：记下来，下拉显示的才是续跑真正在用的那一档
            try:
                self.approvals.bind(sid, approval)
            except ValueError:
                pass
        return code, resp

    def dismiss_interrupted(self, sid, started_at=UNSET):
        with self.lock:
            sess = self.by_sid(sid)
            rec = self.turn_ledger.get(sid)
            if (sess and rec and (started_at is UNSET or rec["started_at"] == started_at)
                    and self.interrupted_info(sess) and self.turn_ledger.discard(sid, expected=rec)):
                return 200, {"ok": True}
        return 409, {"error": "该会话没有匹配的中断回合，请刷新后重试"}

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
                if sid not in self.starting_sids and self.turn_ledger.discard(sid, expected=rec):
                    stale.append(sid)
        if stale:
            util.safe_log(f"[hosted] 清掉 {len(stale)} 条认不出归属的回合记录（转录已不在）", flush=True)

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
        # 网页只拿浏览器副本：正文打码、不含原始 tool_input；
        # 内部审批回写（updatedInput）仍走 Interaction.public()/tool_input
        with self.lock:
            items = [i.browser() for i in self.interactions.values()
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

    def _preference_target(self, sid):
        self.ensure_subagent(sid)
        with self.lock:
            sess = self.by_sid(sid)
            h = self.hosted_by_sid.get(sid)
            if sid in self.starting_sids:
                return None, (409, {"error": "正在启动托管，请刷新后重试"})
            if not sess and not (h and h.alive()):
                return None, (404, {"error": "session not found"})
            if sess and sess.is_subagent:
                return None, (400, {"error": "子代理会话只读，不能修改偏好"})
            return h, None

    def _validated_profile(self, profile):
        """校验 profile 取值：None（跟随项目默认）或已存在的合法名称。"""
        if profile is None:
            return None
        name = validate_profile_name(profile)
        try:
            available = list_profiles(self.cc_switch.profile_dir)
        except Exception:
            available = []
        if name not in available:
            raise ValueError("所选 profile 不存在或不可用")
        return name

    def _apply_session_config(self, sid, profile, model):
        """保存会话 profile/模型覆盖，返回 profile 是否实际变化。

        profile 真正变化且未显式给 model 时清空会话模型覆盖。先写模型再写
        profile，第二步失败时回滚模型，避免两个偏好文件不一致。
        """
        old_profile = self.profiles.get(sid)
        old_model = self.preferences.get(sid)
        if profile != old_profile:
            new_model = None if model is UNSET else model
            try:
                if new_model != old_model:
                    self.preferences.set(sid, new_model)
                self.profiles.set(sid, profile)
            except ValueError:
                if new_model != old_model:
                    try:
                        self.preferences.set(sid, old_model)
                    except ValueError:
                        pass
                raise
            return True
        if model is not UNSET and model != old_model:
            self.preferences.set(sid, model)
        return False

    def set_session_profile(self, sid, profile, model=UNSET):
        """设置会话级 profile 覆盖（null 表示跟随项目默认）与可选的模型覆盖。"""
        h, error = self._preference_target(sid)
        if error:
            return error
        try:
            normalized_profile = self._validated_profile(profile)
            if model is not UNSET:
                model = validate_model(model)
        except ValueError as e:
            return 400, {"error": str(e)}
        if self.profiles.error or self.preferences.error:
            return 500, {"error": self.profiles.error or self.preferences.error}
        if h is not None and h.alive() and (h.current or h.pending or h.processing):
            return 409, {"error": "会话正在执行或排队，请完成后再切换配置"}
        try:
            changed = self._apply_session_config(sid, normalized_profile, model)
        except ValueError as e:
            return 500, {"error": str(e)}
        if changed and h is not None and getattr(h, "status", None) != "exited":
            h.needs_rehost = True
        with self.lock:
            sess = self.by_sid(sid)
        cwd = ((sess.cwd if sess else None)
               or (getattr(h, "cwd", None) if h else None))
        roots = self.project_roots()
        return 200, {
            "selected_profile": self.profiles.get(sid),
            "effective_profile": cc_launch.effective_profile(self, sid, cwd, roots=roots),
            "selected_model": self.preferences.get(sid),
            "effective_model": cc_launch.effective_model(self, sid, cwd, roots=roots),
            "needs_rehost": bool(h and getattr(h, "needs_rehost", False)),
        }

    def set_project_cc(self, cwd, profile=UNSET, model=UNSET):
        """设置项目默认 profile/模型；profile 变化时清空项目模型并失效相关托管。"""
        if not self.known_project_cwd(cwd):
            return 400, {"error": "目标目录不属于已监控项目"}
        roots = self.project_roots()
        root = cc_launch.project_root_cwd(self, cwd, roots=roots)
        try:
            new_profile_arg = profile if profile is UNSET else self._validated_profile(profile)
            if model is not UNSET:
                model = validate_model(model)
        except ValueError as e:
            return 400, {"error": str(e)}
        if self.project_cc.error:
            return 500, {"error": self.project_cc.error}
        old = self.project_cc.get(root) or {"profile": None, "model": None}
        new_profile = old["profile"] if profile is UNSET else new_profile_arg
        profile_changed = new_profile != old["profile"]
        new_model = old["model"] if model is UNSET else model
        if profile_changed and model is UNSET:
            new_model = None
        root_key = _norm_path(root)
        with self.lock:
            hosts = list(self.hosted.values())
        affected = []
        for h in hosts:
            if not getattr(h, "cwd", None):
                continue
            if getattr(h, "selected_profile", None) is not None:
                continue
            if _norm_path(cc_launch.project_root_cwd(self, h.cwd, roots=roots)) == root_key:
                affected.append(h)
        if profile_changed and any(
                h.alive() and (h.current or h.pending or h.processing)
                for h in affected):
            return 409, {"error": "该目录有会话正在执行或排队，请完成后再切换默认配置"}
        try:
            self.project_cc.set(root, profile=new_profile, model=new_model)
        except ValueError as e:
            return 500, {"error": str(e)}
        marked = 0
        if profile_changed:
            for h in affected:
                if getattr(h, "status", None) != "exited":
                    h.needs_rehost = True
                    marked += 1
        return 200, {"project_profile": new_profile, "project_model": new_model,
                     "affected_hosted": marked}

    def mark_affected_hosted(self, profiles=None, all_hosted=False):
        """配置变更后标记受影响且未退出的托管进程需要重托，返回标记数量。"""
        with self.lock:
            hosts = list(self.hosted.values())
        count = 0
        for h in hosts:
            if all_hosted:
                hit = True
            elif profiles is None:
                hit = getattr(h, "profile", None) is not None
            else:
                hit = getattr(h, "profile", None) in profiles
            if hit and getattr(h, "status", None) != "exited":
                h.needs_rehost = True
                count += 1
        return count

    def mark_hosted_for_cwd(self, cwd):
        """标记指定目录（含子目录）下未退出的托管进程需要重托，返回标记数量。"""
        try:
            target = Path(cwd).expanduser().resolve()
        except (OSError, RuntimeError, TypeError):
            return 0
        with self.lock:
            hosts = list(self.hosted.values())
        count = 0
        for h in hosts:
            if getattr(h, "status", None) == "exited":
                continue
            hcwd = getattr(h, "cwd", None)
            if not hcwd:
                continue
            try:
                inside = util.path_is_within(Path(hcwd).expanduser().resolve(), target)
            except (OSError, RuntimeError, TypeError):
                continue
            if inside:
                h.needs_rehost = True
                count += 1
        return count

    def set_approval(self, sid, mode):
        """先切换活动托管进程，成功后再持久化，避免失败时磁盘与内存不一致。"""
        if mode not in APPROVAL_MODES:
            return 400, {"error": "approval 必须是 ask / auto / full / plan / acceptEdits"}
        with self.lock:
            if sid in self.changing_approvals or sid in self.starting_sids:
                return 409, {"error": "托管或审批模式正在变更，请稍后重试"}
            self.changing_approvals.add(sid)
        try:
            return self._change_approval(sid, mode)
        finally:
            with self.lock:
                self.changing_approvals.discard(sid)

    def _change_approval(self, sid, mode):
        h, error = self._preference_target(sid)
        if error:
            return error
        if self.approvals.error:
            return 503, {"error": self.approvals.error}
        previous = None
        if h and h.alive():
            previous = getattr(h, "approval", None)
            try:
                h.set_approval(mode)
            except (RuntimeError, TimeoutError) as e:
                return 409, {"error": f"实时切换失败: {e}"}
        try:
            self.approvals.set(sid, mode)
        except ValueError as e:
            if previous and previous != mode and h.alive() and h.approval == mode:
                try:
                    h.set_approval(previous)
                except (RuntimeError, TimeoutError):
                    return 500, {"error": f"{e}；实时档位无法恢复，请重新核对托管状态"}
            return 500, {"error": str(e)}
        return 200, {"approval": mode}

    def set_effort(self, sid, level):
        """保存思考档位；托管中先在线切换，失败不回滚保存（重托管后生效）。"""
        try:
            normalized = validate_effort(level)
        except ValueError as e:
            return 400, {"error": str(e)}
        h, error = self._preference_target(sid)
        if error:
            return error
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

    @staticmethod
    def _indexed_answers(inter, items):
        """把网页提交的 0 基序号答案还原成协议里的 {问题原文: 答案}。

        网页看到的问题与选项可能已打码，不能用显示文本当键或答案；
        这里只按仍然待处理的原题与原选项映射。返回 (answers, error)。
        """
        questions = inter.questions if isinstance(inter.questions, list) else []
        if not isinstance(items, list) or len(items) != len(questions):
            return None, "答案数量与问题不一致"
        normalized = {}
        for question, item in zip(questions, items):
            if not isinstance(question, dict) or not isinstance(question.get("question"), str):
                return None, "问题格式无效"
            text = question["question"]
            if not isinstance(item, dict):
                return None, "答案格式无效"
            free = item.get("free")
            if isinstance(free, str) and free.strip():
                normalized[text] = free.strip()
                continue
            options = question.get("options") or []
            picked = item.get("options")
            if not isinstance(picked, list) or not picked:
                return None, f"缺少问题答案: {text}"
            if len(picked) > 1 and question.get("multiSelect") is not True:
                return None, f"单选问题只能选一个选项: {text}"
            labels = []
            for index in picked:
                if not isinstance(index, int) or isinstance(index, bool) \
                        or not 0 <= index < len(options):
                    return None, f"选项序号无效: {text}"
                option = options[index]
                label = option.get("label") if isinstance(option, dict) else None
                if not isinstance(label, str):
                    return None, f"选项格式无效: {text}"
                labels.append(label)
            normalized[text] = ", ".join(labels)
        return normalized, None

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
            if behavior == "allow" and (inter.browser().get("preview") or {}).get("unavailable"):
                # 预览无法安全生成时不能盲批：只允许拒绝/跳过，避免用户批准看不见的命令
                return 409, {"error": "审批预览无法安全生成，只能拒绝或跳过"}
            if inter.kind == "choice" and behavior == "allow":
                if "answers_indexed" in body:
                    # 网页约定的作答格式：与问题同序，每项 {free} 或 {options:[序号]}
                    answers, error = self._indexed_answers(inter, body["answers_indexed"])
                    if error:
                        return 400, {"error": error}
                    inter.answers = answers
                else:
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
        return 200, inter.browser()

    # ---------- 事件分发 ----------
    def next_seq(self):
        with self.event_lock:
            self.event_seq += 1
            return self.event_seq

    def emit(self, sess, kind, data, transient=False, browser_data=None):
        """分发事件：自己人（SSE / recent）拿打码后的展示副本，webhook 拿原始事件。

        browser_data 给调用方覆盖投影；不传时按事件类型自动生成。
        源对象与 webhook 协议不变，浏览器不能从任何一路拿到原值。
        """
        if not self.first_scan_done or getattr(self.replay, "active", False):
            return
        if browser_data is None:
            browser_data = browser_event(kind, data)
        # 序号分配、非阻塞入队不可分割，避免不同线程把较小序号投到后面。
        with self.event_lock:
            self.event_seq += 1
            ev = {"ts": util.now_ts(), "seq": self.event_seq,
                  "session": sess.id if sess else None, "type": kind, "data": data}
            browser_ev = {**ev, "data": browser_data}
            if not transient and sess is not None:
                sess.recent.append(browser_ev)
            for q in list(self.subscribers):
                try:
                    q.put_nowait(browser_ev)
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
            util.safe_log(f"[webhook] 队列已满，累计丢弃 {dropped} 个事件", flush=True)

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
            util.safe_log(f"[webhook] 失败: {e}")

    # ---------- 解析一行转录 ----------
    def _set_working(self, sess):
        sess.state = "working"

    def _set_idle(self, sess):
        if sess.state == "idle":
            return
        sess.state = "idle"
        sess.activity = None
        if sess.is_subagent:
            return  # 独立子代理的正常结束不应伪装成父会话的新回复
        # 回合时长近似为最后用户输入到回合结束；供前端过滤短回合通知。
        # api_error 让前端区分"正常完成"和"重试耗尽后的错误收尾"，
        # 后者不能立刻清掉刚显示的错误横幅。
        duration = max(0, util.now_ts() - sess.last_input_ts) if sess.last_input_ts else None
        error = sess.last_api_error if sess.last_api_error else None
        self.emit(sess, "turn_finished", {"last": sess.last_assistant, "duration": duration,
                                          "context_tokens": sess.context_tokens,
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
            if sess.state != "idle" or not sess.last_reply_ts:
                sess.last_reply_ts = sess.last_turn_end_ts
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
            util.safe_log(f"[liveness] 读取 CLI 会话注册表失败: {e}", flush=True)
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
        if not isinstance(obj, dict):
            return
        new_cwd = obj.get("cwd")
        if (isinstance(new_cwd, str) and new_cwd and new_cwd != sess.cwd
                and not self._is_subdir_drift(sess.cwd, new_cwd)):
            sess.cwd = new_cwd
            if not sess.is_subagent:
                key = str(sess.path)
                with self.lock:
                    self._assign_waiting_secret_paths_locked(key, sess.cwd)
        secret_line = getattr(self.replay, "secret_line", None)
        if secret_line is not None:
            try:
                self._observe_secret_line(sess, obj, *secret_line)
            except (OSError, ValueError, RecursionError):
                util.safe_log("[secrets] 新记录检测失败，可按项目手动复查", flush=True)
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
        elif self.first_scan_done and not getattr(self.replay, "active", False):
            sess.last_event_ts = util.now_ts()
        typ = obj.get("type")

        if typ == "ai-title":
            value = obj.get("aiTitle")
            if isinstance(value, str):
                value = mask_text(value)
            sess.ai_title = value or sess.ai_title
            sess.title = sess.custom_title or sess.ai_title or sess.title
            return
        if typ == "custom-title":
            value = obj.get("customTitle")
            if isinstance(value, str):
                value = mask_text(value)
            if value is not None:
                sess.custom_title = value or None
                sess.title = sess.custom_title or sess.ai_title or sess.title
            return
        if typ == "system":
            if obj.get("isSidechain") and not sess.is_subagent:
                return
            subtype = obj.get("subtype")
            if subtype == "turn_duration":
                sess.saw_turn_duration = True
                self._end_turn(sess, ts_epoch, clear_api_error=True)
            elif subtype == "compact_boundary":
                sess.compacted_at = ts_epoch or util.now_ts()
                # 压缩成功后到下一条回复之前没有 assistant 行，usage 无从得知：
                # 手动 /compact 之后会一直停在压缩前的大小，直到用户再发消息。
                # 边界行自带压缩后的 postTokens（CLI 的统计，不含系统提示与工具
                # 定义），先按它降下来；下一条回复的 usage 是实际值，照常覆盖。
                # 旧版 CLI 没有这个字段或数值损坏时保持原值，不能变成 0。
                meta = obj.get("compactMetadata")
                post = meta.get("postTokens") if isinstance(meta, dict) else None
                if isinstance(post, int) and not isinstance(post, bool) and post > 0:
                    sess.context_tokens = post
                self.emit(sess, "context_compacted",
                          {"at": sess.compacted_at, "context_tokens": sess.context_tokens})
            elif subtype in ("api_error", "api_retry"):
                # 上游 503/限流时 CLI 只写这些 system 行，没有 assistant 内容；
                # 记录下来让网页能说明“为什么没反应”（重试会持续到 maxRetries）。
                # 文本优先取 error.formatted，比只有 "Connection error." 的
                # error.message 更能说明是 DNS、网关还是服务端故障。
                data = util.api_error_fields(obj)
                # 会话详情里展示的错误文本先打码；事件本身保持原语义，
                # 浏览器副本由 emit 统一投影
                sess.last_api_error = {"ts": ts_epoch or util.now_ts(), **data,
                                       "text": mask_text(data["text"])}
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
                    self._on_tool_result(sess, b, obj.get("toolUseResult"), sidechain and not sess.is_subagent)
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
                        sess.first_user = clip(mask_text(summary), 80)
                    sess.last_user = clip(mask_text(summary))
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
                    data["text"] = clip(mask_text(text), 300)
                    data["kind"] = util.classify_api_error(
                        text, data.get("status"))   # 分类基于原文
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
            if not sidechain or sess.is_subagent:
                model = msg.get("model")
                # <synthetic> 是错误/占位消息的模型名，不能覆盖真实模型
                if isinstance(model, str) and model and not model.startswith("<synthetic"):
                    sess.model = model
            # 上下文 token 沿用去重时清洗过的数值：类型异常的用量当 0，不让这一行中途抛错
            values = self._count_usage(sess, obj, sidechain, ts_epoch)
            ctx = sum(values) if values else 0
            if ctx > 0 and (not sidechain or sess.is_subagent):
                sess.context_tokens = ctx
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text") and (not sidechain or sess.is_subagent):
                    sess.last_assistant = clip(mask_text(b["text"]))
                    sess.last_api_error = None   # 重试成功，已有正常输出
                    self._set_activity(sess, "output", "模型输出中")
                    self.emit(sess, "assistant_message", {"text": sess.last_assistant,
                                                          "context_tokens": sess.context_tokens})
                elif b.get("type") == "tool_use":
                    self._on_tool_use(sess, b, sidechain and not sess.is_subagent)
            if sidechain and not sess.is_subagent:
                # 子代理（sidechain）在跑：即使它本回合 end_turn，主对话仍在等它的结果
                self._set_working(sess)
            elif msg.get("stop_reason") == "end_turn" and not sess.pending_tools:
                # 助手正常收尾。没见过 turn_duration 的会话（托管/SDK 模式的命令行不写它）
                # 以这条消息为准判定回合结束
                sess.last_end_turn_ts = ts_epoch or util.now_ts()
                # 终端历史不决定本轮是否为 SDK；托管从不补写 turn_duration。
                h = self.hosted_by_sid.get(sess.id)
                sdk = (obj.get("entrypoint") == "sdk-cli" or sess.id in self.busy
                       or (h and h.started_at <= sess.last_end_turn_ts
                           and (h.exited_at is None or sess.last_end_turn_ts <= h.exited_at)))
                if not sess.saw_turn_duration or sess.is_subagent or sdk:
                    sess.last_reply_ts = sess.last_end_turn_ts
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
                   "description": _mask_clip(inp.get("description", ""), 120),
                   "prompt": _mask_clip(inp.get("prompt", ""), 2000),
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
            sess.task_seq += 1
            task_id = str(sess.task_seq)  # Claude Code 任务 id 从 1 递增；若有 tasks 目录会被覆盖校正
            sess.tasks[task_id] = {"id": task_id,
                                   "subject": _mask_value(inp.get("subject", "")),
                                   "description": _mask_value(inp.get("description", "")),
                                   "status": "pending"}
            self.emit(sess, "task_created", dict(sess.tasks[task_id]))
        elif name == "TaskUpdate":
            task = sess.tasks.get(str(inp.get("taskId")))
            if task is not None:
                for k in ("status", "subject", "description"):
                    if k in inp:
                        task[k] = _mask_value(inp[k]) if k != "status" else inp[k]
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

    # ---------- 新转录脱敏 ----------
    @staticmethod
    def _secret_label(sid):
        # 转录文件名与内容都不能直接进入新的诊断日志。
        try:
            import uuid
            return str(uuid.UUID(sid.split("::", 1)[0]))
        except (AttributeError, ValueError):
            return "（会话 ID 未确认）"

    def _assign_waiting_secret_paths_locked(self, parent_key, cwd):
        # 父会话尚未登记或 cwd 未解析时暂存；首次确认后不随父会话迁移。
        if waiting := self.secret_unassigned_paths.pop(parent_key, None):
            root = util.project_root(cwd)
            for key in waiting:
                self.secret_path_roots.setdefault(key, set()).add(root)

    def _observe_secret_line(self, sess, record, offset, raw):
        hits = self.secret_rules.inspect(record)
        if not hits:
            return
        key = str(sess.path)
        # 子代理目录与 <父 SID>.jsonl 并列。用目录名加后缀，不按裸 SID 查找。
        parent_dir = sess.path.parent.parent
        parent_key = str(parent_dir.parent / (parent_dir.name + ".jsonl")) if sess.is_subagent else key
        with self.lock:
            parent = self.sessions.get(parent_key)
            if parent is not None and not parent.is_subagent and parent.cwd:
                root = util.project_root(parent.cwd)
                roots = self.secret_path_roots.setdefault(key, set())
                first_hit = root not in roots
                roots.add(root)
            else:
                waiting = self.secret_unassigned_paths.setdefault(parent_key, set())
                first_hit = key not in waiting
                waiting.add(key)
        if first_hit:
            self.emit(None, "project_secret_detected", {}, transient=True)
        if not config.SECRET_TRANSCRIPT_WRITES:
            if first_hit:
                util.safe_log("[secrets] 新记录命中，暂不自动写入；可按项目复查", flush=True)
            return
        rules = "、".join(sorted({h.rule for h in hits}))
        editable = Counter(h.rule for h in hits if h.editable)
        # 父 CLI 退出不能证明独立子代理转录的实际写入者已退出。
        if sess.is_subagent or not editable or not sess.file_stamp or not all(sess.file_stamp[:2]):
            if not getattr(sess, "secret_manual_notice", False):
                sess.secret_manual_notice = True
                util.safe_log(f"[secrets] {self._secret_label(sess.id)} 有不宜自动改写的命中，"
                              "请按项目手动复查", flush=True)
            return
        mark = self.secret_pending.mark_line(offset, raw + b"\n")
        with self.lock:
            added = self.secret_pending.remember(sess.path, sess.file_stamp[:2], sess.id, mark, editable)
            if added:
                self.secret_writer_epochs.setdefault(sess.id, 0)
        if added:
            util.safe_log(f"[secrets] {self._secret_label(sess.id)} 新增命中 {len(hits)} 处"
                          f"（{rules}），等待确认会话退出", flush=True)

    def _reserve_secret_rewrite(self, sid):
        with self.lock:
            if (sid in self.secret_rewriting or sid in self.busy or sid in self.starting_sids
                    or sid in self.remote_queues):
                return False
            self.secret_rewriting.add(sid)
            return True

    def _release_secret_rewrite(self, sid):
        with self.lock:
            self.secret_rewriting.discard(sid)

    def _secret_writer_state(self, sid):
        with self.lock:
            if sid in self.starting_sids or sid in self.busy:
                return "alive"
            hosted = self.hosted_by_sid.get(sid)
            proc = hosted.proc if hosted else None
            actual_sid = hosted.session_id if hosted else None
            epoch = self.secret_writer_epochs.get(sid, 0)
            if hosted and hosted.status != "exited" and not proc:
                return "unknown"
        observed = self.secret_observed_writers.get(sid)
        if observed is not None and observed[0] != epoch:
            # 服务发起了新写入任务，之前 PID 的退出不能替它背书。
            self.secret_exit.discard(sid)
            self.secret_observed_writers.pop(sid, None)
            observed = None
        if proc and proc.poll() is None:
            if actual_sid == sid:
                writer = secret_processes.hosted_writer(proc)
                if writer is not None:
                    self.secret_exit.observe(sid, writer)
                    self.secret_observed_writers[sid] = (epoch, proc)
            return "alive"
        state = self.secret_exit.sample(config.CLAUDE_DIR, sid)
        if state == "alive":
            self.secret_observed_writers.setdefault(sid, (epoch, None))
        if state == "exited" and (not observed or (proc and observed[1] is not proc)):
            return "unknown"
        return state

    def _drain_secret_candidates(self):
        if not config.SECRET_TRANSCRIPT_WRITES:
            return
        for entry in self.secret_pending.snapshot():
            if self.shutdown_event.is_set():
                break
            try:
                status = self._rewrite_secret_candidate(entry)
            except Exception:
                # 异常消息可能含正文或凭据；只出固定诊断。
                status = "failed"
                self.secret_pending.finish(entry, status)
            with self.lock:
                still_pending = any(p.writer_sid == entry.writer_sid for p in self.secret_pending.snapshot())
                if not still_pending:
                    self.secret_writer_epochs.pop(entry.writer_sid, None)
            if not still_pending:
                self.secret_observed_writers.pop(entry.writer_sid, None)
                self.secret_exit.discard(entry.writer_sid)
        if self.shutdown_event.is_set():
            self.secret_exit.close()

    def _rewrite_secret_candidate(self, entry):
        if not config.SECRET_TRANSCRIPT_WRITES:
            return "unsupported"
        sid = entry.writer_sid
        if self._secret_writer_state(sid) != "exited" or not self._reserve_secret_rewrite(sid):
            return "busy"
        try:
            key = str(entry.path)
            with self.scan_locks_guard:
                scan_lock = self.scan_locks.setdefault(key, threading.Lock())
            with scan_lock:
                # 快照后、取得文件锁前，轮询可能登记了更多行。一次带走同代全部命中，
                # 否则替换换代后，剩余旧偏移已无法使用。
                latest = next((p for p in self.secret_pending.snapshot() if p.path == entry.path), None)
                if not latest or latest.identity != entry.identity or latest.writer_sid != sid:
                    return "stale"
                entry = latest
                with self.lock:
                    sess = self.sessions.get(key)
                    current = bool(sess and sess.file_stamp and sess.file_stamp[:2] == entry.identity)
                    if current and (sess.backfilling or sess.buf):
                        return "busy"
                    scanned_size = sess.offset if current else 0
                if not current:
                    self.secret_pending.finish(entry, "stale")
                    return "stale"
                try:
                    st = entry.path.stat()
                except FileNotFoundError:
                    self.secret_pending.finish(entry, "stale")
                    return "stale"
                if (st.st_dev, st.st_ino) != entry.identity:
                    self.secret_pending.finish(entry, "stale")
                    return "stale"
                if st.st_size != scanned_size:
                    return "busy"

                def still_safe(source):
                    st = os.fstat(source.fileno())
                    return (not self.shutdown_event.is_set()
                            and (st.st_dev, st.st_ino, st.st_size) == (*entry.identity, scanned_size)
                            and self._secret_writer_state(sid) == "exited")

                result = rewrite_file(entry.path, self.secret_rules, selection=entry.marks,
                                      mark_key=self.secret_pending.mark_key, allow_write=still_safe)
                if result.status == "changed":
                    util.safe_log(f"[secrets] {self._secret_label(sid)} 已在会话退出后清理新命中",
                                  flush=True)
                    # 强制后续扫描走换代路径，但不要用旧摘要覆盖新代缓存。
                    self._scan_path_locked(entry.path, sid, None, False)
                    self.maintenance_wakeup.set()
                self.secret_pending.finish(entry, result.status)
                return result.status
        finally:
            self._release_secret_rewrite(sid)

    def _secret_replace_busy(self, sess, parent, check_sid):
        """网页手动替换的活跃写入者检查；不能确认安全时按忙处理。"""
        with self.lock:
            if self.shutdown_event.is_set():
                return True
            sids = {sess.id, check_sid}
            if any(sid in self.busy or sid in self.starting_sids or sid in self.remote_queues
                   for sid in sids):
                return True
            for sid in sids:
                hosted = self.hosted_by_sid.get(sid)
                if hosted is not None:
                    proc = getattr(hosted, "proc", None)
                    if (getattr(hosted, "status", None) != "exited"
                            or (proc is not None and proc.poll() is None)):
                        return True
            for target in (sess, parent):
                if target is None:
                    continue
                if target.backfilling or target.remote_pending or target.buf:
                    return True
                try:
                    if target.summary(self.stale_after)["state"] == "working":
                        return True
                except Exception:
                    return True
        try:
            probe = secret_processes.probe_registered_writers(config.CLAUDE_DIR, check_sid)
        except Exception:
            return True
        try:
            if not probe.reliable or probe.processes:
                return True
        finally:
            probe.close()
        return False

    def replace_secret_finding(self, sess, project, line, rule, version):
        """按网页报告确认的单个命中在写入保护内原地脱敏；返回 (HTTP 状态码, JSON 体)。"""
        if not config.SECRET_WEB_REPLACE:
            return 501, {"status": "unsupported"}
        if (sess is None or not isinstance(line, int) or isinstance(line, bool) or line < 1
                or not isinstance(rule, str) or not rule
                or not isinstance(version, str) or not version):
            return 400, {"status": "invalid"}
        try:
            from .secret_report import finding_version, project_contains
        except ImportError:
            return 501, {"status": "unsupported"}
        key = str(sess.path)
        if sess.is_subagent:
            parent_dir = sess.path.parent.parent
            parent_key = str(parent_dir.parent / (parent_dir.name + ".jsonl"))
            check_sid = sess.parent_id or parent_dir.name
        else:
            parent_key = key
            check_sid = sess.id
        reserve_ids = {sess.id, check_sid}
        with self.lock:
            if self.sessions.get(key) is not sess:
                return 409, {"status": "stale"}
            parent = self.sessions.get(parent_key) if sess.is_subagent else sess
            owner = parent if sess.is_subagent else sess
            if not owner or not owner.cwd or not project_contains(project, owner.cwd):
                return 409, {"status": "stale"}
            if any(sid in self.secret_rewriting for sid in reserve_ids):
                return 423, {"status": "busy"}
            self.secret_rewriting.update(reserve_ids)
        try:
            with self.scan_locks_guard:
                scan_lock = self.scan_locks.setdefault(key, threading.Lock())
            with scan_lock:
                with self.lock:
                    if self.sessions.get(key) is not sess:
                        return 409, {"status": "stale"}
                    current_parent = self.sessions.get(parent_key) if sess.is_subagent else sess
                    if sess.is_subagent and current_parent is not parent:
                        return 409, {"status": "stale"}
                    parent = current_parent
                if self._secret_replace_busy(sess, parent, check_sid):
                    return 423, {"status": "busy"}
                try:
                    info = os.lstat(sess.path)
                except OSError:
                    return 409, {"status": "stale"}
                if not stat.S_ISREG(info.st_mode):
                    return 409, {"status": "stale"}
                stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if not sess.file_stamp or tuple(sess.file_stamp[:2]) != stamp[:2]:
                    return 409, {"status": "stale"}
                expected = finding_version(self.secret_pending.mark_key, sess.id,
                                           sess.path, stamp, line, rule)
                if not hmac.compare_digest(expected, version):
                    return 409, {"status": "stale"}

                def still_safe(source):
                    if self.shutdown_event.is_set():
                        return False
                    current = os.fstat(source.fileno())
                    if ((current.st_dev, current.st_ino, current.st_size,
                         current.st_mtime_ns) != stamp):
                        return False
                    return not self._secret_replace_busy(sess, parent, check_sid)

                try:
                    result = rewrite_file(sess.path, self.secret_rules, selection=None,
                                          mark_key=None, allow_write=still_safe,
                                          line_rules={line: {rule}})
                except Exception:
                    return 500, {"status": "failed"}
                if result.status == "changed":
                    counts = dict(result.counts)
                    util.safe_log(
                        f"[secrets] {self._secret_label(sess.id)} 已按网页请求替换 "
                        f"{sum(counts.values())} 处命中", flush=True)
                    self._scan_path_locked(sess.path, sess.id, sess.parent_id, sess.is_subagent)
                    self.maintenance_wakeup.set()
                    return 200, {"status": "changed", "counts": counts}
                if result.status == "unchanged":
                    return 200, {"status": "unchanged"}
                if result.status in ("stale", "invalid"):
                    return 409, {"status": result.status}
                if result.status == "busy":
                    return 423, {"status": "busy"}
                if result.status == "unsupported":
                    return 501, {"status": "unsupported"}
                return 500, {"status": "failed"}
        finally:
            with self.lock:
                for sid in reserve_ids:
                    self.secret_rewriting.discard(sid)

    def _schedule_secret_work(self):
        now = time.monotonic()
        if (config.SECRET_TRANSCRIPT_WRITES and not self.shutdown_event.is_set() and now >= self.secret_work_at
                and self.secret_pending.snapshot()
                and (self.secret_worker is None or not self.secret_worker.is_alive())):
            self.secret_work_at = now + config.LIVENESS_SCAN_SECONDS
            self.secret_worker = threading.Thread(target=self._drain_secret_candidates,
                                                  daemon=True, name="session-secrets")
            self.secret_worker.start()

    # ---------- 轮询文件 ----------
    def _scan_cache_obj(self):
        """延迟初始化扫描缓存，避免不扫描文件的测试读写真实缓存。"""
        if self.scan_cache is None:
            self.scan_cache = ScanCache(config.CLAUDE_DIR / "claude-sessions" / "scan-cache.json")
            self.scan_cache_entries = self.scan_cache.load()
            if self.scan_cache.error:
                util.safe_log(f"[scan-cache] {self.scan_cache.error}", flush=True)
            else:
                util.safe_log(f"[scan-cache] 已加载 {len(self.scan_cache_entries)} 个会话状态", flush=True)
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
        # 首轮登记刚完成，在线 SID 判定完整：清掉旧归档里 SID 已在新路径在线的
        # 条目，重启后也能自愈（与普通清理/重载共用同一条去重规则）。
        usage_history.reconcile_online(self)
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
    def _read_tail(path, offset, identity=None):
        """读取 offset 之前的最后 4 KiB，用于校验缓存前缀未被重写。"""
        if offset <= 0:
            return b""
        start = max(0, offset - config.SCAN_TAIL_SAMPLE_BYTES)
        try:
            with open(path, "rb") as f:
                if identity is not None:
                    stamp = os.fstat(f.fileno())
                    if (stamp.st_dev, stamp.st_ino) != identity:
                        return None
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

    @staticmethod
    def _path_ids(path):
        """从转录路径推导 (sid, parent_id, is_subagent)。

        子代理路径 projects/<proj>/<parent>/subagents/agent-*.jsonl 还原为
        `<parent>::agent-<suffix>`；主转录直接取文件名。
        """
        if path.parent.name == "subagents":
            parent_id = path.parent.parent.name
            stem = path.stem
            suffix = stem[6:] if stem.startswith("agent-") else stem
            return f"{parent_id}::agent-{suffix}", parent_id, True
        return path.stem, None, False

    @staticmethod
    def _birth_ns(stat):
        """文件创建时间（纳秒）；平台不可靠时返回 None。"""
        born = getattr(stat, "st_birthtime_ns", None)
        if born is None and os.name == "nt":
            # Python 3.9–3.11 在 Windows 上仍用 ctime 表示创建时间
            born = stat.st_ctime_ns
        return born

    @staticmethod
    def _header_cwd(path):
        """从转录开头补出 cwd：只登记不解析时避免列表按存储目录名归组。"""
        try:
            with open(path, "rb") as stream:
                head = stream.read(64 * 1024)
        except OSError:
            return None
        for raw in head.split(b"\n")[:8]:
            try:
                record = json.loads(raw.decode("utf-8", "replace"))
            except (ValueError, TypeError):
                continue
            cwd = record.get("cwd")
            if isinstance(cwd, str) and cwd:
                return cwd
        return None

    def _restore_or_new(self, path, sid, parent_id, is_subagent, stamp):
        """命中同一文件的有效缓存时恢复累计状态。"""
        entry = (self.scan_cache_entries or {}).get(str(path))
        cached_id = entry.get("file_identity") if entry else None
        if (cached_id == list(stamp[:2]) and all(stamp[:2])
                and stamp[3] >= entry["offset"]):
            tail = self._read_tail(path, entry["offset"], stamp[:2])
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

    def _scan_path(self, path, sid, parent_id, is_subagent, register_only=False):
        """同一路径由 scan_lock 串行化整个读取-提交过程（轮询线程与
        ensure_subagent 的 HTTP 线程可能并发扫同一文件）。

        返回是否新登记了路径；register_only 时只登记、不读正文。
        """
        key = str(path)
        with self.scan_locks_guard:
            scan_lock = self.scan_locks.setdefault(key, threading.Lock())
        with scan_lock:
            return self._scan_path_locked(path, sid, parent_id, is_subagent,
                                          register_only=register_only)

    def _scan_path_locked(self, path, sid, parent_id, is_subagent, register_only=False):
        """增量读取单个转录文件；缓存命中时只解析新增字节。

        调用方持有该路径的 scan_lock；stat、读取文件和缓存尾部校验都在
        mon.lock 外执行，只有注册、截断判定和 offset 提交持锁。
        返回是否新登记了路径；register_only 时完成登记后立即返回。
        """
        key = str(path)
        try:
            stat = path.stat()
        except OSError:
            return False
        size = stat.st_size
        stamp = (getattr(stat, "st_dev", None), getattr(stat, "st_ino", None),
                 getattr(stat, "st_mtime_ns", None), size)
        with self.lock:
            sess = self.sessions.get(key)
            created = sess is None
        old = sess.file_stamp if sess else None
        rewritten = bool(sess and size < sess.offset)
        if old and stamp != old and sess.offset:
            # 原地等长替换、文件轮换、或在两次采样之间截断并重新长到旧 offset 以上。
            rewritten = rewritten or old[:2] != stamp[:2] or size <= old[3]
            if not rewritten:
                tail = self._read_tail(path, sess.offset, stamp[:2])
                if tail is None:
                    return False
                rewritten = tail != sess.tail_sample
        if sess is None or rewritten:
            if rewritten:
                sess = self._new_session(sid, path, parent_id, is_subagent)
            else:
                sess = self._restore_or_new(path, sid, parent_id, is_subagent, stamp)
            if register_only and sess.cwd is None and (created or rewritten):
                # 只登记不解析时补一个 cwd，避免列表短暂按存储目录名归组。
                sess.cwd = self._header_cwd(path)
            born = self._birth_ns(stat)      # 只 stat 一次，展示静音与检测水位共用
            # 启动回填、缓存换代、重载登记与“文件早于服务启动”都静音首次回填；
            # 此后的追加仍可检查。
            if (not self.first_scan_done or rewritten or is_subagent
                    or key in self.scan_cache_entries or register_only
                    or (born is not None and born < self.secret_started_ns)):
                sess.replay_until = size
            # 通知继续遵循首轮静音；检测另以创建时间界定真正的新文件。
            # 没有可靠创建时间的平台保守跳过首次读到的历史部分。
            if (rewritten or key in self.scan_cache_entries or born is None
                    or born < self.secret_started_ns):
                sess.secret_replay_until = size
            sess.backfilling = size > sess.offset or b"\n" in sess.buf
            # 恢复的摘要只属于经过校验的这一代，即使随后打开时已经换代。
            sess.file_stamp = stamp
            with self.lock:
                self.sessions[key] = sess
                if not sess.is_subagent and sess.cwd:
                    self._assign_waiting_secret_paths_locked(key, sess.cwd)
                if rewritten or (not sess.offset and key in self.scan_cache_entries):
                    self.cache_dirty = True
                if not rewritten:
                    self.emit(sess, "session_discovered", {"path": str(path)})
            if sess.usage_v != config.USAGE_VERSION:
                # offset 是已读位置，buf 中的整行尚未计入旧统计。
                self._schedule_usage_recount(sess, max(0, sess.offset - len(sess.buf)))
        if register_only:
            # 只登记本轮对账需要的身份/offset：正文留给正常轮询分批解析。
            return created
        if sess.remote_pending:
            # 正文在子进程里解析：结果交回之前不读这个文件
            return created
        if self._dispatch_remote(sess, path, sid, parent_id, is_subagent, stamp, size):
            return created
        offset = sess.offset
        buffered = len(sess.buf)
        unchanged = size == offset and b"\n" not in sess.buf
        if unchanged:
            with self.lock:
                sess.file_stamp = stamp
            # 父转录没有新增：子代理目录按节奏看一次
            self._follow_agent_usage(sess, path, force=False)
            return created
        if buffered >= config.SCAN_MAX_BYTES_PER_TICK and b"\n" in sess.buf:
            # 积压的完整行已经够下一轮解析的量：先消化缓冲，暂不读新字节，
            # 否则“读得多、解析得少”会让 buf 无限增长。含未完成长行时仍要继续读。
            chunk = b""
        else:
            try:
                with open(path, "rb") as f:
                    fs = os.fstat(f.fileno())
                    if (fs.st_dev, fs.st_ino) != stamp[:2] or fs.st_size < size:
                        return False
                    f.seek(offset)
                    # 只读有限字节：超大转录首次回填时，未读部分留在文件里，
                    # 不会滞留在内存或写进扫描缓存
                    chunk = f.read(config.SCAN_MAX_BYTES_PER_TICK)
            except OSError:
                # 文件在 stat 与 open 之间被删除/轮转：跳过本次，下轮重试
                return False
        # 只切出本轮要处理的行，其余原封不动留在缓冲；无需在全局锁里复制大行。
        *lines, pending_buf = (sess.buf + chunk).split(b"\n", config.SCAN_MAX_LINES_PER_TICK)
        with self.lock:
            sess.file_stamp = stamp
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
        self._parse_lines(sess, lines, offset - buffered)
        with self.lock:
            sess.offset = offset + len(chunk)
            sess.buf = pending_buf
            sess.backfilling = sess.offset < size or b"\n" in pending_buf
            if chunk:
                if len(chunk) >= config.SCAN_TAIL_SAMPLE_BYTES:
                    sess.tail_sample = chunk[-config.SCAN_TAIL_SAMPLE_BYTES:]
                else:
                    sess.tail_sample = (sess.tail_sample + chunk)[-config.SCAN_TAIL_SAMPLE_BYTES:]
            sess.scan_baseline = None
            self.cache_dirty = True
        # 父转录本轮有新增：子代理转录跟读一次
        self._follow_agent_usage(sess, path, force=True)
        return created

    def _parse_lines(self, sess, lines, start):
        """解析一批完整行；start 是第一行在文件里的字节位置。

        回填水位之前的行不推送事件，检测水位之前的行不做密钥检测（两个水位都由
        调用方事先设在会话上）。轮询线程与冷回填的子进程共用这一段。
        """
        parsed = start
        try:
            for ln in lines:
                begin = parsed
                parsed += len(ln) + 1
                if not ln.strip():
                    continue
                self.replay.active = parsed <= sess.replay_until
                self.replay.secret_line = ((begin, ln)
                                           if parsed > sess.secret_replay_until else None)
                try:
                    self.handle_line(sess, ln.decode("utf-8", "replace"))
                except Exception as e:
                    util.safe_log(f"[scan] 解析转录行失败 ({self._secret_label(sess.id)}:{parsed}): "
                                  f"{type(e).__name__}")
        finally:
            self.replay.active = False
            self.replay.secret_line = None

    def _dispatch_remote(self, sess, path, sid, parent_id, is_subagent, stamp, size):
        """需要整份重读的静音历史交给子进程解析；返回 True 表示本轮到此为止。

        只派发还没读过、整份都在回填与检测水位之内的主转录：子进程按登记时的
        长度解析，期间追加的字节和之后的轮询仍走上面的实时规则。子代理转录是
        用户点名才加载的，量小，不绕进程池。
        """
        pool = self.backfill_pool
        if (pool is None or sess.is_subagent or sess.remote_tried or sess.offset or sess.buf
                or size < config.BACKFILL_MIN_BYTES
                or sess.replay_until < size or sess.secret_replay_until < size):
            return False
        sess.remote_pending = True
        sess.remote_tried = True
        sess.backfilling = True
        if sess.cwd is None:
            # 列表先能按项目归组，不必等统计回来
            sess.cwd = self._header_cwd(path)
        identity = [stamp[0], stamp[1]]
        with self.lock:
            if self.remote_started_at is None:
                self.remote_started_at = util.now_ts()
        submitted = pool.submit(
            backfill.parse_transcript, (str(path), sid, parent_id, is_subagent, size, identity),
            lambda result: self._finish_remote(sess, path, sid, parent_id, is_subagent,
                                               stamp, result))
        if not submitted:
            sess.remote_pending = False
            sess.backfilling = False
        return submitted

    def _finish_remote(self, sess, path, sid, parent_id, is_subagent, stamp, result):
        """子进程解析完毕（收集线程）：核对文件身份后，把结果当作缓存命中登记。

        解析期间文件被替换、截短或已不在时，登记立即作废并按“只登记”重新登记，
        正文留给下一轮（会话不会从列表里消失）。子进程失败时解除占位，轮询线程
        从头部按原来的方式分批解析；服务关闭或进程池被中断时不记失败日志。
        """
        key = str(path)
        interrupted = backfill.is_interruption(result) \
            or bool(getattr(self.backfill_pool, "closed", False))
        fresh = None
        if isinstance(result, dict):
            # 子进程交回的状态不合格时按失败处理，不能让会话一直占着位置
            try:
                fresh = self._remote_session(sess, path, sid, parent_id, is_subagent,
                                             stamp, result)
            except Exception as e:
                result = e
        with self.scan_locks_guard:
            scan_lock = self.scan_locks.setdefault(key, threading.Lock())
        reregister = False
        applied_fresh = False
        with scan_lock:
            with self.lock:
                current = self.sessions.get(key) is sess
                if fresh is not None and current:
                    with sess.usage_lock:
                        fresh.agent_usage = sess.agent_usage
                        fresh.agent_pending = sess.agent_pending
                        fresh.agent_checked_at = sess.agent_checked_at
                    self.sessions[key] = fresh
                    applied_fresh = True
                elif isinstance(result, BaseException):
                    if current:
                        sess.remote_pending = False      # 退回逐轮解析
                elif current:
                    del self.sessions[key]               # 已换代或已不在
                    reregister = True
                if current:
                    self.cache_dirty = True
                self._note_remote_finished_locked(applied=applied_fresh,
                                                  quiet=interrupted)
            if applied_fresh:
                # 回填结束后看一次子代理目录，它们的用量首读也交给进程池；
                # 与轮询线程一样在父转录的扫描锁内做
                self._follow_agent_usage(fresh, path, force=True)
        if applied_fresh:
            self._apply_cwd_migrations()
        if reregister:
            # 立即重新登记：回填与检测水位按新文件计算，不留“会话不在”的空档
            self._scan_path(path, sid, parent_id, is_subagent, register_only=True)
            self._apply_cwd_migrations()
        elif isinstance(result, BaseException) and not interrupted:
            util.safe_log(f"[backfill] 并行解析失败，改由轮询线程解析 "
                          f"({self._secret_label(sid)}): {type(result).__name__}", flush=True)

    @staticmethod
    def _remote_session(sess, path, sid, parent_id, is_subagent, stamp, result):
        """按子进程交回的状态生成新会话；文件已换代或已不在时返回 None。

        stamp 是派发时的 (设备号, 文件号, 修改时间, 长度)。长度没变而修改时间变了，
        说明文件被原地改写过（文件号不变），同样按换代处理。
        """
        try:
            now = path.stat()
        except OSError:
            return None
        if ((now.st_dev, now.st_ino) != stamp[:2] or now.st_size < result["offset"]
                or (now.st_size == stamp[3] and now.st_mtime_ns != stamp[2])):
            return None
        fresh = Monitor._new_session(sid, path, parent_id, is_subagent)
        fresh.restore_cache(result["state"])
        fresh.offset = result["offset"]
        fresh.buf = result["buf"]
        fresh.tail_sample = result["tail"]
        fresh.file_stamp = (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_size)
        fresh.replay_until = sess.replay_until
        fresh.secret_replay_until = sess.secret_replay_until
        fresh.cli_live, fresh.seen_live = sess.cli_live, sess.seen_live
        fresh.recent = sess.recent
        fresh.backfilling = now.st_size > fresh.offset or b"\n" in fresh.buf
        return fresh

    def _note_remote_finished_locked(self, applied, quiet):
        """一批并行回填全部交回后打一行用时；调用方持有 mon.lock。

        只数真正登记上的；被取消或进程池被中断的那批不打汇总。
        """
        if applied:
            self.remote_finished += 1
        if any(s.remote_pending for s in self.sessions.values()) or self.remote_started_at is None:
            return
        started = self.remote_started_at
        finished = self.remote_finished
        self.remote_started_at = None
        self.remote_finished = 0
        if finished and not quiet:
            util.safe_log(f"[backfill] 并行回填 {finished} 份转录，"
                          f"用时 {util.now_ts() - started:.1f} 秒", flush=True)

    def request_reload(self):
        """安排一次重载：只排队并唤醒扫描线程，返回 (HTTP 状态码, 响应体)。"""
        root = config.CLAUDE_DIR / "projects"
        if not root.is_dir():
            return 503, {"error": "转录目录不可用"}
        thread = self.scan_thread
        if thread is None or not thread.is_alive():
            return 503, {"error": "扫描线程未运行"}
        with self.lock:
            pending = self.reload_pending
            self.reload_pending = True
        self.maintenance_wakeup.set()
        return 202, {"queued": True, "pending": pending}

    def _reload_queued(self):
        """是否已有可执行的重载请求（首轮扫描完成之后才算）。"""
        with self.lock:
            return self.reload_pending and self.first_scan_done

    def _reload_reconcile(self, paths):
        """登记全部路径、强制清理已不在原路径的会话并广播事件。

        只做登记与 stat 对账，不解析正文；正文留给正常轮询分批完成。
        """
        added = 0
        for path in paths:
            sid, parent_id, is_subagent = self._path_ids(path)
            if self._scan_path(path, sid, parent_id, is_subagent, register_only=True):
                added += 1
        present = {str(path) for path in paths}
        self._apply_cwd_migrations()
        with self.lock:
            # 有路径没能登记（stat/读取暂时失败）：保守跳过归档与删除，
            # 否则可能把“暂时读不到的新路径”当成已删除，之后在线统计再双计。
            incomplete = bool(present - set(self.sessions))
        # 清理旧归档里 SID 已在新路径在线的重复条目（重启后也能自愈）
        reconciled = usage_history.reconcile_online(self)
        removed, kept, partial = self._force_retire(
            present, allow_archive=not incomplete)
        partial = partial or incomplete or not reconciled
        if incomplete:
            util.safe_log("[scan] 重新加载登记不完整，本轮保留待清理会话", flush=True)
        with self.lock:
            self.cache_dirty = True
            total = len(self.sessions)
        self.save_scan_cache()
        stats = {"added": added, "removed": removed, "kept": kept,
                 "partial": partial, "total": total}
        util.safe_log(
            f"[scan] 重新加载完成：新增 {added}、移除 {removed}、保留 {kept}"
            + ("（部分完成）" if partial else ""), flush=True)
        self.emit(None, "sessions_reloaded", stats, transient=True)
        return stats

    def _force_retire(self, present, allow_archive=True):
        """强制清理转录已不在原路径的会话（忽略 30 秒宽限与项目目录存在性）。

        present 是本轮枚举到的路径。只 stat 候选：懒加载的子代理不在枚举里，
        但文件还在时保留；其它 OSError 视为暂时读不了，同样保留。
        allow_archive=False 时保守保留全部待清理条目（登记遍历不完整）。
        返回 (removed, kept, partial)。
        """
        with self.lock:
            candidates = [(key, sess) for key, sess in self.sessions.items()
                          if key not in present]
        missing = {}
        for key, sess in candidates:
            try:
                sess.path.stat()
            except FileNotFoundError:
                missing[key] = sess
            except OSError:
                continue          # 暂时读不了（权限/路径过长）：保留
        if not missing:
            return 0, 0, False
        if not allow_archive:
            return 0, len(missing), True
        partial = False
        with self.lock:
            cleanable = {}
            for key, sess in missing.items():
                if self.sessions.get(key) is not sess:
                    continue
                hosted = self.hosted_by_sid.get(sess.id)
                if (sess.scan_baseline or sess.cli_live or sess.id in self.busy
                        or sess.id in self.starting_sids or sess.id in self.secret_rewriting
                        or (hosted and hosted.alive())):
                    continue      # 运行中：保留，计入 kept
                cleanable[key] = sess
            # 子代理用量已计入父会话，不归档；主转录整批交给归档器——
            # 它在同一把锁下按 SID 排除仍在其它路径在线的条目（移动场景），
            # 同一 SID 的多份死转录只保留 last_event_ts 最新的一份。
            dead_entries = {
                key: {"session": sess.cache_state(), "offset": sess.offset,
                      "tail_sha256": hashlib.sha256(sess.tail_sample).hexdigest()}
                for key, sess in cleanable.items() if not sess.is_subagent}
        if dead_entries:
            with self.history_lock:
                archived = self._archive_dead_usage(dead_entries)
            if not archived:
                partial = True
        removed_keys = []
        with self.lock:
            for key, sess in cleanable.items():
                if key in dead_entries and partial:
                    continue      # 归档失败：保留条目，下次重载重试
                if self.sessions.get(key) is not sess:
                    continue
                hosted = self.hosted_by_sid.get(sess.id)
                if (sess.scan_baseline or sess.cli_live or sess.id in self.busy
                        or sess.id in self.starting_sids or sess.id in self.secret_rewriting
                        or (hosted and hosted.alive())):
                    continue
                del self.sessions[key]
                removed_keys.append(key)
                self.scan_cache_entries.pop(key, None)
                self._unarchived_usage.pop(key, None)
                self.missing_since.pop(key, None)
                self.resume_attempts.pop(sess.id, None)
                self.secret_path_roots.pop(key, None)
                self.secret_unassigned_paths.pop(key, None)
                for waiting in self.secret_unassigned_paths.values():
                    waiting.discard(key)
                self.cache_dirty = True
            live_sids = {s.id for s in self.sessions.values()}
            for sid in list(self.secret_writer_epochs):
                if (sid not in live_sids and sid not in self.hosted_by_sid
                        and sid not in self.starting_sids):
                    del self.secret_writer_epochs[sid]
        with self.msg_locks_guard:
            for key in removed_keys:
                if key not in self.msg_active:
                    self.msg_cache.pop(key, None)
                    self.msg_locks.pop(key, None)
                    self.msg_lru.pop(key, None)
        return len(removed_keys), len(missing) - len(removed_keys), partial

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
        with self.lock:
            reload_now = self.reload_pending and self.first_scan_done
            if reload_now:
                self.reload_pending = False
        if reload_now:
            self._reload_reconcile(paths)
        for path in paths:
            with self.lock:
                # 本轮遍历中又来了重载请求：当前文件处理完后中断，下一轮优先对账
                if self.reload_pending and self.first_scan_done:
                    break
            sid, parent_id, is_subagent = self._path_ids(path)
            self._scan_path(path, sid, parent_id, is_subagent)
        self._apply_cwd_migrations()
        self._archive_cleaned_transcripts()
        self._retire_missing({str(path) for path in paths}, include_subagents)
        self._prune_turn_ledger()
        if self._merge_task_dirs():
            self.cache_dirty = True
        self._refresh_liveness()
        self.maybe_save_cache(force=not self.first_scan_done)

    def _retire_missing(self, present, include_subagents):
        """只移除连续缺失且项目目录仍在线的会话；归档失败保留原状态重试。"""
        now = util.now_ts()
        # 懒加载的子代理不在 paths 中，只低频核对已经打开过的文件，不枚举整棵目录。
        check_subagents = include_subagents or now - self.last_lazy_prune >= config.TRANSCRIPT_MISSING_GRACE
        if check_subagents:
            self.last_lazy_prune = now
        with self.lock:
            candidates = [(key, sess) for key, sess in self.sessions.items()
                          if key not in present and (not sess.is_subagent or check_subagents)]
        for key in self.missing_since.keys() & present:
            self.missing_since.pop(key)
        dead = {}
        for key, sess in candidates:
            try:
                sess.path.stat()
            except FileNotFoundError:
                project_dir = sess.path.parent
                if sess.is_subagent:
                    project_dir = project_dir.parent.parent
                if not project_dir.is_dir():
                    self.missing_since.pop(key, None)
                    continue
            except OSError:
                continue
            else:
                self.missing_since.pop(key, None)
                continue
            if now - self.missing_since.setdefault(key, now) < config.TRANSCRIPT_MISSING_GRACE:
                continue
            with self.lock:
                h = self.hosted_by_sid.get(sess.id)
                if (self.sessions.get(key) is not sess or sess.scan_baseline or sess.cli_live
                        or sess.id in self.busy or sess.id in self.starting_sids
                        or sess.id in self.secret_rewriting or (h and h.alive())):
                    continue
                dead[key] = {"session": sess.cache_state(), "offset": sess.offset,
                             "tail_sha256": hashlib.sha256(sess.tail_sample).hexdigest()}
        if not dead:
            return
        # 本轮枚举到、但没能登记的路径（暂时读不到）里已有同一 SID：说明文件可能
        # 刚被移动，旧路径不能当成删除归档，否则新路径恢复后会与在线用量双计。
        # 已登记的同 SID 路径不算——同一 SID 出现在多个项目目录是既有情况。
        with self.lock:
            unregistered = present - set(self.sessions)
        present_sids = {Path(key).stem for key in unregistered
                        if Path(key).parent.name != "subagents"}
        for key, sess in candidates:
            if key in dead and not sess.is_subagent and sess.id in present_sids:
                dead.pop(key, None)
                self.missing_since.pop(key, None)
        if not dead:
            return
        with self.history_lock:
            # 子代理用量已经计入父会话，不因懒加载缓存回收而创建历史文件。
            parents = {key: dead[key] for key, sess in candidates if key in dead and not sess.is_subagent}
            if parents and not self._archive_dead_usage(parents):
                return
            with self.lock:
                for key, sess in candidates:
                    if key in dead and self.sessions.get(key) is sess and not sess.scan_baseline:
                        del self.sessions[key]
                        self.resume_attempts.pop(sess.id, None)
                        self.scan_cache_entries.pop(key, None)
                        self._unarchived_usage.pop(key, None)
                        self.missing_since.pop(key, None)
                        self.cache_dirty = True
        with self.msg_locks_guard:
            for key in dead:
                if key not in self.msg_active:
                    self.msg_cache.pop(key, None)
                    self.msg_locks.pop(key, None)
                    self.msg_lru.pop(key, None)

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
                    sid, parent_id, _ = self._path_ids(path)
                    self._scan_path(path, sid, parent_id, True)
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
        self._apply_cwd_migrations()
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
                        "file_identity": list(sess.file_stamp[:2]) if sess.file_stamp else None,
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
                    "file_identity": list(sess.file_stamp[:2]) if sess.file_stamp else None,
                    "offset": sess.offset,
                    "tail_sha256": hashlib.sha256(sess.tail_sample).hexdigest(),
                    "buf": base64.b64encode(sess.buf).decode("ascii"),
                    "session": sess.cache_state(),
                }
            # 转录已清理、但用量还没并进历史的条目照原样留着，下次启动再并
            for key, entry in self._unarchived_usage.items():
                entries.setdefault(key, entry)
            self.cache_dirty = False
            self.last_cache_save = util.now_ts()
        try:
            self.scan_cache.save(entries)
            self.scan_cache_entries = self.scan_cache.files
        except (OSError, TypeError, ValueError) as e:
            self.cache_dirty = True
            util.safe_log(f"[scan-cache] 保存失败: {e}", flush=True)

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
                util.safe_log(f"[usage] 重算失败 ({where}): {e.__class__.__name__}: {e}", flush=True)
            finally:
                self.usage_recount_queue.task_done()
        if self.usage_recounted:
            util.safe_log(f"[usage] 已校正 {self.usage_recounted} 个旧会话的用量", flush=True)
        if self.agent_usage_scanned:
            util.safe_log(f"[usage] 已统计 {self.agent_usage_scanned} 份子代理转录的用量", flush=True)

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
                # usage_seen 记录，必须先算；跨日差值回补首次出现的桶。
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
            # Windows 的 DirEntry.stat 不带可靠 inode；原子改写后不能沿用旧字节偏移。
            files = []
            with os.scandir(sub_dir) as entries:
                for name in sorted(entry.name for entry in entries
                                   if entry.name.startswith("agent-") and entry.name.endswith(".jsonl")):
                    try:
                        st = (sub_dir / name).stat()
                    except FileNotFoundError:
                        continue
                    files.append((name, st.st_size, (st.st_dev, st.st_ino) if st.st_ino else None))
        except FileNotFoundError:
            files = []            # 没有子代理目录，或整个目录已被删掉
        except OSError:
            return False          # 暂时读不了的目录：状态不动，下次再看
        changed = False
        schedule = []
        reread = []               # 没有桶的旧状态：(文件名, 待替换的旧对象)
        budget = config.AGENT_USAGE_TICK_BYTES     # 本轮还能读多少字节
        with sess.usage_lock:
            present = {name for name, _, _ in files}
            for name in set(sess.agent_usage) | set(sess.agent_pending):
                if name not in present:
                    # 目录里没了的文件（含已登记未完成的）：丢掉状态
                    sess.agent_usage.pop(name, None)
                    sess.agent_pending.discard(name)
                    changed = True
            for name, size, identity in files:
                au = sess.agent_usage.get(name)
                if au is None:
                    if name not in sess.agent_pending:
                        schedule.append(name)          # 新出现的文件
                    continue
                if not au.has_buckets or (identity is not None and au.file_identity != identity):
                    # 旧状态缺桶或身份、或子文件已换代：保留当前显示直到整份重读完成。
                    if name not in sess.agent_pending:
                        reread.append((name, au))
                    continue
                if size < au.offset:
                    # 被截断：丢掉状态，重新从头读
                    del sess.agent_usage[name]
                    schedule.append(name)
                    changed = True
                    continue
                rebuild = size < au.pos or au.needs_replay
                start = au.offset if rebuild else au.pos
                if rebuild and size == start:
                    au.reset_open()  # 已确认未封口的消息被整个截掉
                    changed = True
                if size > start:
                    if budget <= 0:
                        # 本轮额度用完：余下的下一轮接着读（agent_checked_at 保持 0）
                        sess.agent_more = True
                        break
                    # 增量解析在 usage_lock 内进行：落盘快照读不到封口一半的状态。
                    # 先喂给副本、读完再整体替换：读失败时原状态不动
                    trial = au.copy()
                    if rebuild:
                        trial.reset_open()
                    step = config.AGENT_USAGE_CHUNK_BYTES
                    while True:
                        end = usage.scan_usage_lines(
                            sub_dir / name, trial.pos, trial.feed,
                            limit=min(size, trial.pos + step), identity=identity)
                        # 窗口里没有完整行（单行比窗口还长）：放大窗口再读，
                        # 直到有进展或读到文件末尾，不能永远停在同一个位置
                        if end is None or end is usage.RECOUNT_ABORTED \
                                or end != start or end >= size or step >= size:
                            break
                        step *= 8
                    if end is None or end is usage.RECOUNT_ABORTED or (end == start and not rebuild):
                        continue
                    budget -= end - start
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

        服务刚启动、缓存缺失时这里有成千份子代理转录要读：这段时间内的首读交给
        冷回填的子进程池；其余时候（以及没有进程池时）由后台线程从头读完。
        """
        pool = self.backfill_pool
        if old is None and pool is not None and self._agent_pool_active():
            with sess.usage_lock:
                sess.agent_pending.add(name)
            if pool.submit(backfill.scan_agent, (str(path), name),
                           lambda result: self._finish_remote_agent(sess, path, name, result)):
                return
            with sess.usage_lock:
                sess.agent_pending.discard(name)
        with sess.usage_lock:
            sess.agent_pending.add(name)
        job = ("agent", sess, path, name, old)
        if self.usage_recount_inline:
            self._run_agent_backfill(job)
            return
        self.usage_recount_queue.put(job)
        self._start_usage_recount_thread()

    def _agent_pool_active(self):
        """子代理转录的首读是否交给子进程：轮询线程已开始运行、启动后的
        BACKFILL_AGENT_WINDOW_SECONDS 之内，且不是测试用的同步模式。"""
        if self.usage_recount_inline or self.started_monotonic is None:
            return False
        return time.monotonic() - self.started_monotonic < config.BACKFILL_AGENT_WINDOW_SECONDS

    def _finish_remote_agent(self, sess, path, name, result):
        """子进程读完一份子代理转录（收集线程）：核对文件身份后并回父会话。

        读失败时与后台线程一样把名字留在 agent_pending（重启后会重来）；读完
        发现文件已换代时丢掉结果，下一次看子代理目录时重新登记。
        """
        state = None
        if backfill.is_interruption(result) or getattr(self.backfill_pool, "closed", False):
            # 服务关闭或进程池被中断：不记失败；名字退回未登记，下次看目录时重来
            with sess.usage_lock:
                sess.agent_pending.discard(name)
                sess.agent_checked_at = 0.0
            return
        replaced = False
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], list):
            row, end = result
            try:
                stamp = path.stat()
            except OSError:
                stamp = None
            # 落盘形式有文件号时（9 个元素）核对；子进程没取到文件号的直接采信
            identity = row[-1] if len(row) == 9 else [stamp.st_dev, stamp.st_ino] if stamp \
                else None
            if stamp is not None and identity == [stamp.st_dev, stamp.st_ino]:
                state = usage.AgentUsage.from_list([row]).get(name)
                if state is not None:
                    state.pos = end
            else:
                replaced = True
        if state is not None:
            self._apply_agent_backfill(("agent", sess, path, name, None), state)
        elif replaced:
            # 读完发现文件已不在或换了：丢掉结果，下一次看子代理目录时重新登记
            with sess.usage_lock:
                sess.agent_pending.discard(name)
                sess.agent_checked_at = 0.0
        else:
            # 读失败：与后台线程一样，名字留在 agent_pending，本次运行不再重试
            util.safe_log(f"[usage] 子代理用量统计失败 ({path})", flush=True)

    def _run_agent_backfill(self, job):
        """从头读完一份子代理转录并并回父会话（首读，或给没有桶的旧状态补桶）。

        读失败或服务关闭时名字留在 agent_pending：不再重试、只记一行日志
        （持续报错的文件不该每轮刷屏），重启后会重来。返回是否已并回。
        """
        _, sess, path, name, old = job
        try:
            stamp = path.stat()
        except OSError:
            stamp = None
        identity = (stamp.st_dev, stamp.st_ino) if stamp and stamp.st_ino else None
        au = usage.AgentUsage(file_identity=identity)
        result = (usage.scan_usage_lines(path, 0, au.feed, identity=identity,
                                         should_stop=self.shutdown_event.is_set,
                                         pause=self.shutdown_event.wait) if stamp else None)
        if result is None:
            util.safe_log(f"[usage] 子代理用量统计失败 ({path})", flush=True)
            return False
        if result is usage.RECOUNT_ABORTED:
            return False
        try:
            now = path.stat()
        except OSError:
            now = None
        if now is None or (identity is not None and (now.st_dev, now.st_ino) != identity):
            with sess.usage_lock:
                sess.agent_pending.discard(name)
                sess.agent_checked_at = 0.0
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
        return usage_history.load_usage_history(self)

    def _archive_dead_usage(self, dead):
        return usage_history.archive_dead_usage(self, dead)

    def usage_report(self, days=None):
        return usage_history.usage_report(self, days)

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
                    tasks[str(t["id"])] = {"id": str(t["id"]),
                                           "subject": _mask_value(t.get("subject", "")),
                                           "description": _mask_value(t.get("description", "")),
                                           "status": t.get("status", "pending")}
            with self.lock:
                if self.sessions.get(key) is not sess:
                    continue
                # 目录存在但文件被清空时也要清掉旧任务；目录不存在时保留转录推断结果
                if tasks != sess.tasks:
                    sess.tasks = tasks
                    changed = True
        return changed

    def _sample_processes(self):
        with self.lock:
            snapshot = dict(self.hosted)
        self.orphans.sample(snapshot)
        # 保留最近的退出摘要供查询；历史 job 另持有 owner，不依赖注册表。
        exited = sorted((h for h in snapshot.values() if h.status == "exited"),
                        key=lambda h: getattr(h, "exited_at", None) or 0)
        with self.lock:
            expired = {h.hid for h in exited[:max(0, len(exited) - config.EXITED_HOST_LIMIT)]}
            for hid in expired:
                self.hosted.pop(hid, None)
            # init 校正可能同时留下 resume_id 与实际 sid 的路由，不能删掉新 owner。
            for sid, h in list(self.hosted_by_sid.items()):
                if h.hid in expired:
                    del self.hosted_by_sid[sid]

    def run(self, interval):
        self.scan_thread = threading.current_thread()
        self.started_monotonic = time.monotonic()
        scan_failed = False
        try:
            while not self.shutdown_event.is_set():
                try:
                    self.scan_once()
                    self._schedule_secret_work()
                    self.last_scan_success = util.now_ts()
                    scan_failed = False
                    if not self.first_scan_done:
                        self.first_scan_done = True
                        util.safe_log(f"[monitor] 初次扫描完成，发现 {len(self.sessions)} 个会话")
                except Exception as e:
                    scan_failed = True
                    util.safe_log(f"[scan] 错误: {e}")
                now = util.now_ts()
                if self.maintenance_wakeup.is_set() or now - self.last_awake_check >= 15:
                    self.maintenance_wakeup.clear()
                    self.last_awake_check = now
                    try:
                        self._apply_keep_awake()
                    except Exception as e:
                        util.safe_log(f"[system] 推迟睡眠评估失败: {e}")
                if now - self.last_orphan_sample >= 60:
                    self.last_orphan_sample = now
                    try:
                        self._sample_processes()
                    except Exception as e:
                        util.safe_log(f"[system] 残留进程采样失败: {e}")
                # 重载请求若落在 scan_once 期间，共用的 wake 事件可能已被上面的
                # keep-awake 分支 clear 掉；这里先处理再等，避免等满一个轮询间隔。
                # 本轮扫描失败（如目录暂时不可读）或目录消失时回落到正常等待，
                # 否则 pending 没被消费会形成空转热循环。
                if (self._reload_queued() and not scan_failed
                        and (config.CLAUDE_DIR / "projects").is_dir()):
                    continue
                if not self.shutdown_event.is_set():
                    self.maintenance_wakeup.wait(interval)
        finally:
            if self.secret_worker is not None:
                self.secret_worker.join(timeout=1)
            if self.secret_worker is None or not self.secret_worker.is_alive():
                self.secret_exit.close()
            if self.awake_held:
                try:
                    system.set_keep_awake(False)
                    self.awake_held = False
                except (OSError, system.SystemInfoUnavailable):
                    pass
            # 正在并行回填的子进程不必做完：结束它们，未完成的转录留给下次启动
            self.backfill_pool.close()
            self.maybe_save_cache(force=True)
