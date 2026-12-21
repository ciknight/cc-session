"""Hosted：服务自己启动并长期持有的 claude 进程（stream-json 双向通信）。"""
import atexit
import json
import secrets
import subprocess
import threading
import time
import uuid
import weakref
from collections import deque

from session_preferences import (APPROVAL_MODES, EFFORT_LEVELS, default_effort,
                                 default_model, effort_args, model_args, validate_model)

from . import cc_launch, config, util
from .util import clip, _arg_index, _arg_present, _merge_hook_settings, message_text
from .interactions import Interaction
from .secret_display import StreamMask, mask_text
from .tool_tasks import ToolTaskTracker
from .transcript import _tool_input_data


# 解释器正常退出时兜底回收常驻进程；Windows 被强杀时不保证执行，
# 残留仍由 OrphanWatcher 观察。弱引用避免阻止 Hosted 被回收。
_LIVE_HOSTED = weakref.WeakSet()

# 流式工具参数只累计不转发；超过该长度视为异常大输入，停止累积并等转录落盘
_STREAM_INPUT_LIMIT = 256 * 1024
# 思考预览按累计全文发送；超过该长度后停止追加，正式内容仍以转录为准
_STREAM_TEXT_LIMIT = 20_000

# 审批档位 -> 命令行权限模式。询问与全部允许都是 default：区别只在服务是否自动放行
CLI_PERMISSION_MODE = {"full": "default", "ask": "default", "auto": "auto", "plan": "plan",
                       "acceptEdits": "acceptEdits"}
# 命令行权限模式 -> 审批档位（system/status 回写用）；表外的模式（dontAsk 等）忽略
APPROVAL_OF_CLI_MODE = {"default": "ask", "bypassPermissions": "full", "auto": "auto",
                        "plan": "plan", "acceptEdits": "acceptEdits"}
# 服务自己刚切换过档位后的宽限：这段时间里到达的状态帧可能是切换前的旧状态，不回写
_STATUS_GRACE_SECONDS = 0.5


def _mask_error_value(value):
    """错误字段可能是字符串或 {message/formatted/connection} 结构：递归打码展示副本。"""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {key: _mask_error_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_error_value(item) for item in value]
    return value


def _terminate_process(proc, grace=5.0, lock=None):
    """先关 stdin 让 CLI 正常收尾，超时再 terminate/kill。

    grace 取 5 秒：与官方 SDK 一致，给 CLI 足够时间把最后一轮内容刷进转录。
    lock 为 Hosted.write_lock，避免关闭管道与发送线程并发写撞车。
    """
    if proc is None or proc.poll() is not None:
        return

    def close_stdin():
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass

    if lock is not None and lock.acquire(timeout=1.0):
        try:
            close_stdin()
        finally:
            lock.release()
    else:
        close_stdin()
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except (OSError, ValueError):
        pass
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except (OSError, ValueError):
        pass


def _shutdown_hosted():
    for host in list(_LIVE_HOSTED):
        try:
            _terminate_process(getattr(host, "proc", None),
                               lock=getattr(host, "write_lock", None))
        except Exception:
            pass
        try:
            cleanup = getattr(host, "_cleanup_env_settings", None)
            if cleanup is not None:
                cleanup()
        except Exception:
            pass


atexit.register(_shutdown_hosted)


class Hosted:
    """服务自己启动并长期持有的 claude 进程（stream-json 双向通信）。

    消息到达后立即写进进程 stdin，不等待上一轮结束：CLI 自己维护命令队列，
    会在工具轮之间把新消息折叠进当前回合（absorbed_mid_turn），必要时还能
    抢占刚开始、尚未输出的回合。因此网页连续发送时不必等整轮跑完。
    `self.pending` 是“尚未终态”的消息（含已写入 CLI 队列的），
    `_claimed` 表示发送线程已领取、`_written` 表示已交给 CLI。
    会话照常写 ~/.claude/projects 的转录文件，所以原有的监听逻辑无需改动。
    """

    def __init__(self, mon, cwd, resume_id=None, selected_model=None, approval=None,
                 effort=None, resume_source=None, profile=None, selected_profile=None,
                 profile_default_model=None, profile_effort=None, launch_model=None):
        self.mon, self.cwd, self.resume_id = mon, cwd, resume_id
        self.hid = "h-" + secrets.token_hex(4)
        self.session_id = resume_id
        self.profile = profile
        self.selected_profile = selected_profile
        self.profile_default_model = profile_default_model
        self.profile_effort = profile_effort if profile_effort in EFFORT_LEVELS else None
        self.launch_model = launch_model
        self.env_settings_path = None
        # 续跑被打断的回合时销掉的那条记录（{"sid": 会话 id, "rec": 记录}）。续跑消息
        # 真正写进命令行之前它都算"没交接出去"：这之前进程退出，或这条消息收尾
        # （写失败、被取消、被接管），就把记录原样放回去（_restore_resume_source_locked）
        self.resume_source = resume_source
        self.resume_job_id = None       # 首条消息（续跑提示）的 job id
        self.selected_model = selected_model
        self.effort = effort if effort in EFFORT_LEVELS else None
        self.process_effort = None    # 常驻进程当前档位（spawn 或在线切换后）
        self.commands = []            # system/init 广播的指令目录（去 / 前缀、排序）
        self.init_model = None        # system/init 报告的当前模型（兜底展示）
        self.applied_model = None     # CLI get_settings applied.model
        self.applied_effort = None    # CLI get_settings applied.effort
        self.applied_effort_known = False   # 是否已从 CLI 得知 effort（区分未知与已知为 null）
        self._settings_seq = 0
        self._settings_inflight = False
        self._settings_dirty = False
        self.approval = approval or (mon.approvals.get(resume_id) if resume_id else "full")
        self._approval_arg = approval      # 调用方显式给的档位（init 后记成会话偏好）
        self.owned_cli_mode = None       # 服务自己设过的命令行权限模式（启动参数或在线切换）
        self.cli_permission_mode = None  # 命令行最近上报的权限模式（system/init、system/status）
        self._status_grace_until = 0.0   # 该时刻之前到达的状态帧视为迟到的旧状态，不回写档位
        if launch_model is not None:
            self.process_model = launch_model
        elif selected_model is not None:
            self.process_model = selected_model
        else:
            self.process_model = default_model(mon.claude_args)
        self.proc = None
        self.stderr_thread = None
        self.lock = threading.RLock()
        self.ready = threading.Condition(self.lock)
        self.write_lock = threading.Lock()
        self.pending = deque()          # (text, job, model)
        self.awaiting_result = {}       # command_uuid -> 已 completed、只等补齐回复的 job
        self._submit_seq = 0            # 无 UUID 的旧协议按提交顺序匹配，fast 意图也用此顺序
        self.current = None             # 正在执行的 job
        self.processing = False          # 正在控制握手/切换模型或等待本轮结果
        self.status = "starting"        # starting | running | exited
        self.exited_at = None           # 迟到的转录可按时间区分托管回合与后续终端回合
        self.returncode = None
        self.turns = 0
        self.started_at = util.now_ts()
        self.stderr_tail = deque(maxlen=30)
        self.control_timeout = 60
        self.control_seq = 0
        self.control_waiters = {}
        self.initialized = False
        self.stopping = False
        self.control_failed = False
        self.needs_rehost = False
        self.interrupting = False
        self.interrupt_target = None   # 被中断的 job；只取消这一轮，不误伤后续消息
        self.lifecycle_seen = False
        # 已在本地收尾、随后可能仍会收到 command_lifecycle 的 uuid（中断/取消排队项）。
        # 只为过滤“外部回合”噪声，容量有限，收到对应终态帧即移除。
        self.resolved_commands = deque()
        self.resolved_command_set = set()
        self.max_resolved_commands = 128
        self.last_api_retry = None     # 最近一次上游重试，用于诊断 5xx/限流
        self.last_rate_limit = None    # 最近一次 rate_limit_event（status/resets_at/utilization）
        self.fast_mode = None          # fast 开关意图（服务侧记录，CLI 的 /fast 是会话级）
        self._fast_confirmed = (0, None)  # 最近一次成功执行的（提交序号，意图）
        self._fast_intents = {}        # 尚未结算的 fast 命令，保持提交顺序
        self.fast_mode_state = None    # CLI 上报的 fast 状态（off/cooldown/on，见 _update_fast_mode）
        self.fast_mode_reason = None   # CLI 上报的不可用原因（sdk_opt_in_required 等，开放集合）
        self.last_conversation_reset = None  # /clear 等场景的 conversation_reset
        self.pending_conversation_reset = None  # 等下一帧 session_id 出现后迁移会话
        self.stream_text = ""          # 当前 job 的流式文本聚合（已打码的安全前缀）
        self.stream_job = None
        self.stream_revision = 0    # 流式文本每次变化的递增版本；前端不按长度择新
        self.part_revision = 0      # thinking / tool 预览块每次发出的递增版本
        self.last_delta_emit = 0.0
        self._last_delta_revision = 0
        self._stream_closed = False  # 回合被接管后，迟到的文本增量不再写进聚合
        self._stderr_mask = StreamMask()
        self._stderr_buf = ""
        # 流式预览块（thinking / tool_use）：id -> 状态。只发给网页做临时展示，
        # 转录落盘后前端按 tool_use_id / 文本对账移除。
        self.stream_blocks = {}
        self.stream_index = {}          # 当前 message 的 content block index -> 块 id
        self.stream_msg_id = ""
        self.last_part_emit = 0.0
        self.max_queued = 32
        # 正在执行的命令的实时输出：跟读命令行写的任务输出文件，以 tool_output 事件发出。
        # 构造时不起线程，第一次 task_started 登记时才起；会话 id 在 init 前后可能变，用函数取
        self.tool_tasks = ToolTaskTracker(
            self._emit_tool_output, lambda: self.session_id or self.hid,
            tasks_root=config.TOOL_TASKS_ROOT)

    def alive(self):
        return self.proc is not None and self.status == "running" and not self.stopping

    def default_model(self):
        """当前生效的默认模型：项目默认 → profile 默认 → --claude-args。"""
        value = cc_launch.effective_model(self.mon, self.session_id, self.cwd)
        if value is not None:
            return value
        if self.profile_default_model is not None:
            return self.profile_default_model
        return default_model(self.mon.claude_args)

    def default_effort(self):
        """当前生效的默认思考档位：显式会话档位 → profile 档位 → --claude-args。"""
        if self.effort is not None:
            return self.effort
        if self.profile_effort is not None:
            return self.profile_effort
        return default_effort(self.mon.claude_args)

    def _cleanup_env_settings(self):
        path = getattr(self, "env_settings_path", None)
        self.env_settings_path = None
        if path is not None:
            cc_launch.remove_temp_settings(path)

    def _sess(self):
        with self.mon.lock:
            return self.mon.by_sid(self.session_id)

    def start(self, first_text, profile_patch=None):
        cmd = [self.mon.claude_bin, "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--include-partial-messages",
               "--permission-prompt-tool", "stdio"]
        if self.resume_id:
            # --resume 的值是可选的，单 token 形式避免 dash 开头的值被当成新参数
            cmd += [f"--resume={self.resume_id}"]
        else:
            # 预生成 session id，使首轮开始前就能关联审批和事件
            if not self.session_id:
                self.session_id = str(uuid.uuid4())
            cmd += [f"--session-id={self.session_id}"]
        # 自动 / 只读规划 / 自动改文件要带命令行模式；询问与全部允许沿用用户设置的默认模式。
        # 用户 --claude-args 里给了 --permission-mode 时不追加、也不算服务自己的
        cli_mode = CLI_PERMISSION_MODE.get(self.approval)
        if (cli_mode and cli_mode != "default"
                and not _arg_present(self.mon.claude_args, "--permission-mode")):
            cmd += ["--permission-mode", cli_mode]
            self.owned_cli_mode = cli_mode
        spawn_args = list(self.mon.claude_args)
        hook_settings = None
        if self.mon.http_port and self.mon.hook_token:
            hook_settings = {"hooks": {"PreToolUse": [{
                "matcher": "AskUserQuestion",
                "hooks": [{"type": "command", "command": self.mon.hook_command(),
                           "timeout": 604800}]}]}}
        if profile_patch is not None:
            spawn_args, settings_path = cc_launch.prepare_profile_launch(
                spawn_args, profile_patch, hook_settings)
            cmd += ["--settings", str(settings_path)]
            self.env_settings_path = settings_path
        elif hook_settings is not None:
            idx, current = _arg_index(spawn_args, "--settings")
            if idx is None:
                cmd += ["--settings", json.dumps(hook_settings, separators=(",", ":"))]
            elif current and current.lstrip().startswith("{"):
                try:
                    existing = json.loads(current)
                except json.JSONDecodeError:
                    existing = None
                merged = (_merge_hook_settings(existing, hook_settings)
                          if isinstance(existing, dict) else None)
                if merged is None:
                    util.safe_log("[hosted] 已有 --settings 无法合并，跳过 AskUserQuestion hook 注册")
                else:
                    merged_json = json.dumps(merged, separators=(",", ":"))
                    if spawn_args[idx] == "--settings":
                        spawn_args[idx + 1] = merged_json
                    else:
                        spawn_args[idx] = "--settings=" + merged_json
            else:
                util.safe_log("[hosted] --settings 指向文件，跳过 AskUserQuestion hook 注册")
        model_for_launch = (self.launch_model if self.launch_model is not None
                            else self.selected_model)
        effort_for_launch = (self.effort if self.effort is not None
                             else self.profile_effort)
        try:
            cmd += effort_args(model_args(spawn_args, model_for_launch), effort_for_launch)
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, cwd=self.cwd,
                                         env=util.child_env(cwd=self.cwd))
        except Exception:
            self._cleanup_env_settings()
            raise
        _LIVE_HOSTED.add(self)
        self.status = "running"
        self.process_effort = effort_for_launch
        threading.Thread(target=self._read_out, daemon=True).start()
        self.stderr_thread = threading.Thread(target=self._read_err, daemon=True)
        self.stderr_thread.start()
        threading.Thread(target=self._send_loop, daemon=True).start()
        return self.send(first_text, self.selected_model)

    def send(self, text, model=None):
        return self._enqueue(text, model)

    def _enqueue(self, text, model, fast=None):
        if self.needs_rehost:
            return 409, {"error": "项目 cc-switch 配置已更改；请退出托管后重新托管以加载新配置"}
        if self.status == "exited" or self.stopping or self.control_failed:
            return 409, {"error": "hosted process is stopping or cannot safely continue; rehost it"}
        try:
            model = validate_model(model)
        except ValueError as e:
            return 400, {"error": str(e)}
        job = self.mon._new_job(self.session_id or self.hid, text, model, owner=self)
        # 回包带服务端打码后的正文：网页在转录处理到这条消息之前据此回显
        echo_text = mask_text(message_text(text))
        with self.ready:
            job["command_uuid"] = str(uuid.uuid4())
            job["session"] = self.session_id or self.hid
            if self.status == "exited" or self.stopping or self.control_failed:
                self.mon._terminal_job_locked(job, "failed", error="hosted process is stopping")
                code, response = 409, {"error": job["error"]}
            elif sum(1 for item in self.pending if item[1] is not self.current) >= self.max_queued:
                self.mon._terminal_job_locked(job, "failed", error="hosted send queue is full")
                code, response = 429, {"error": "hosted send queue is full"}
            else:
                self._submit_seq += 1
                job["_seq"] = self._submit_seq
                if self.resume_source is not None and self.resume_job_id is None:
                    self.resume_job_id = job["id"]
                if fast is not None:
                    self._fast_intents[self._submit_seq] = fast
                    self.fast_mode = fast
                self.pending.append((text, job, model))
                self.ready.notify_all()
                code, response = 202, {"job_id": job["id"], "status": "queued", "hosted": self.hid,
                                       "text": echo_text}
        self.mon.queue_changed(job["session"])
        return code, response

    def _write(self, obj):
        """调用者持 write_lock，不持状态锁。锁序 write_lock → ready → mon.lock。"""
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except ValueError as e:
            # stop 关闭 stdin 后的并发写入抛 ValueError，归入 BrokenPipe 路径
            raise BrokenPipeError(str(e)) from e

    def _control(self, subtype, timeout=None, **params):
        with self.lock:
            self.control_seq += 1
            request_id = f"monitor-{self.hid}-{self.control_seq}"
            event = threading.Event()
            self.control_waiters[request_id] = {"event": event}
        try:
            with self.write_lock:
                self._write({"type": "control_request", "request_id": request_id,
                             "request": {"subtype": subtype, **params}})
        except (BrokenPipeError, OSError) as e:
            with self.lock:
                self.control_waiters.pop(request_id, None)
            raise RuntimeError(f"控制请求写入失败: {e}") from e
        if not event.wait(self.control_timeout if timeout is None else timeout):
            with self.lock:
                self.control_waiters.pop(request_id, None)
            raise TimeoutError(f"控制请求超时: {subtype}")
        with self.lock:
            waiter = self.control_waiters.pop(request_id, {})
        if waiter.get("error"):
            raise RuntimeError(f"控制请求失败: {waiter['error']}")
        return waiter.get("response", {})

    def refresh_applied_settings(self, timeout=5, _seq=None):
        """查询 CLI 生效中的模型/思考档位；只保留 applied 的摘要，不保存 settings 原文。"""
        data = self._control("get_settings", timeout=timeout)
        with self.ready:
            if _seq is not None and _seq != self._settings_seq:
                return
            applied = data.get("applied") if isinstance(data, dict) else None
            if not isinstance(applied, dict):
                return
            model = applied.get("model")
            if isinstance(model, str) and model.strip():
                self.applied_model = model
            if "effort" in applied:
                effort = applied.get("effort")
                self.applied_effort = effort if effort in EFFORT_LEVELS else None
                self.applied_effort_known = True

    def _schedule_settings_refresh(self):
        with self.lock:
            self._settings_seq += 1
            if self.status == "exited" or self.stopping:
                return
            if self._settings_inflight:
                self._settings_dirty = True
                return
            self._settings_inflight = True
            seq = self._settings_seq
        self._start_settings_refresh_thread(seq)

    def _start_settings_refresh_thread(self, seq):
        def run():
            try:
                try:
                    self.refresh_applied_settings(_seq=seq)
                except (RuntimeError, TimeoutError, OSError, ValueError):
                    pass
            finally:
                next_seq = None
                with self.lock:
                    self._settings_inflight = False
                    if self._settings_dirty and self.status != "exited" and not self.stopping:
                        self._settings_dirty = False
                        self._settings_inflight = True
                        next_seq = self._settings_seq
                    else:
                        self._settings_dirty = False
                if next_seq is not None:
                    self._start_settings_refresh_thread(next_seq)
        threading.Thread(target=run, daemon=True).start()

    def _write_user(self, job, text):
        # 中断与写入共用这一道门：先进入的用户帧一定排在 interrupt 之前；
        # 若中断先进入，复核会看到已取消或待中断标志，不会漏写一条到下一轮。
        with self.write_lock:
            with self.ready:
                if (job.get("finished_at") is not None or not self._pending_has_locked(job)
                        or self.interrupt_target is job or self.stopping or self.status == "exited"):
                    job["_writing"] = False
                    return False
            self._write({"type": "user", "uuid": job["command_uuid"],
                         "message": {"role": "user", "content": text}})
            with self.ready:
                job["_writing"] = False
                job["_written"] = True
                if job["id"] == self.resume_job_id:
                    self.resume_source = None
                self.ready.notify_all()
            return True

    def _send_loop(self):
        try:
            # rapidFollowupPreempt：回合还没输出内容时，新消息可让 CLI 直接接管
            # 当前回合（system/turn_preempted），网页端等待更短。
            try:
                self._control("initialize", hooks=None, rapidFollowupPreempt=True)
            except RuntimeError:
                # 旧版 CLI 明确拒绝未知字段时退回基础 initialize
                self._control("initialize", hooks=None)
            self.initialized = True
            self._schedule_settings_refresh()
            while True:
                with self.ready:
                    item = self._next_unsent_locked()
                    while item is None and not self.stopping and self.status != "exited":
                        self.ready.wait()
                        item = self._next_unsent_locked()
                    if self.stopping or self.status == "exited":
                        break
                    text, job, model = item
                    target = (model if model is not None
                              else (self.default_model() or default_model(self.mon.claude_args)))
                    # 忙时切模型会连带改变正在跑或排在 CLI 队列里的回合：这条消息要等
                    # 当前回合结束、且自己成为队首（前面的消息都已处理完）后再切。
                    # 模型相同的普通追发不受影响，仍然立即写入 CLI 队列。
                    if target != self.process_model and (
                            self.current is not None
                            or (self.pending and self.pending[0][1] is not job)):
                        self.ready.wait_for(
                            lambda: self.stopping or self.status == "exited"
                            or job.get("finished_at") is not None
                            or not self._pending_has_locked(job)
                            or (self.current is None and self.pending
                                and self.pending[0][1] is job))
                        continue
                    if job.get("finished_at") is not None or not self._pending_has_locked(job):
                        continue
                    # 领取即视为当前回合：cancel_job 对已领取项返回 409，
                    # 与旧的“popleft 即 running”语义一致。
                    job["_claimed"] = True
                    job["_writing"] = True
                    if self.current is None and self.pending[0][1] is job:
                        self._start_turn_locked(job)
                    self.processing = True
                self.mon.queue_changed(job["session"])
                try:
                    target = (model if model is not None
                              else (self.default_model() or default_model(self.mon.claude_args)))
                    if target != self.process_model:
                        self._control("set_model", model=target)
                        self.process_model = target
                        self._schedule_settings_refresh()
                    if not self._write_user(job, text):
                        self._finish_job(job, "cancelled")
                except (RuntimeError, TimeoutError, BrokenPipeError, OSError) as e:
                    with self.ready:
                        self._settle_fast_intent_locked(job)
                        self.mon._terminal_job_locked(job, "failed", error=str(e))
                        job["_writing"] = False
                        self.pending = deque(it for it in self.pending if it[1] is not job)
                        self._release_turn_locked(job)  # 写失败，执行登记作废
                        self._restore_resume_source_locked(job)
                        self.control_failed = isinstance(e, (TimeoutError, BrokenPipeError, OSError)) or "控制" in str(e)
                        if self.control_failed:
                            self.stopping = True
                        self.ready.notify_all()
                    self.mon.queue_changed(job["session"])
                    if self.control_failed:
                        break
                    continue
                # 不再等待上一轮结束：继续把后面的消息写进 CLI 队列
        except Exception as e:
            # 发送线程是唯一的队列消费者，意外退出（包括序列化失败）也必须停止接单。
            with self.ready:
                self.control_failed = True
                self.stopping = True
            util.safe_log(f"[hosted] {self.hid} 发送线程失败: {e}")
        finally:
            with self.ready:
                self.processing = False
                if self.control_failed:
                    for _, job, _ in self.pending:
                        if job is self.current and not job.get("_written"):
                            self._release_turn_locked(job)
                        self._settle_fast_intent_locked(job)
                        self.mon._terminal_job_locked(
                            job, "failed", error="托管进程无法安全发送后续消息")
                    self.pending.clear()
                    self.current = None
                    self._restore_resume_source_locked()
                self.ready.notify_all()
            self.mon.queue_changed(self.session_id)
            if self.control_failed and self.proc and self.proc.poll() is None:
                self.proc.terminate()

    # ---------- 没跑完的回合登记 ----------

    def _start_turn_locked(self, job):
        self.current = self.stream_job = job
        self.processing = True
        job["status"] = "running"
        job["_turn_owner"] = job["id"]
        self.stream_text = ""
        self.stream_revision += 1
        self._last_delta_revision = self.stream_revision
        self._stream_closed = False
        self.last_delta_emit = 0.0
        self._reset_stream_parts_locked()
        self._register_turn_locked(job)

    def _set_stream_text_locked(self, text):
        """更新流式聚合（调用方持有 ready）；返回是否有变化。"""
        if text == self.stream_text:
            return False
        self.stream_text = text
        self.stream_revision += 1
        return True

    def _release_turn_locked(self, job):
        """CLI 已给终态：释放执行槽，不等 result，也不让迟到的收尾清掉下一轮。"""
        if self.interrupt_target is job:
            self.interrupt_target = None
            self.interrupting = False
        if self.current is job:
            self.current = None
            self.processing = False
            self._finish_turn(job)
        if self.stream_job is job:
            self._set_stream_text_locked("")
            self.stream_job = None
            self._reset_stream_parts_locked()
        self.ready.notify_all()

    def _register_turn_locked(self, job):
        """托管进程开始执行一轮：登记到回合登记表，服务被杀后重启才认得出它没跑完。

        调用者持有 ready；登记表只用自己的锁，不在持有它时拿别的锁。
        started_at 取开始执行的时刻而不是提交时间：排队中的消息在上一轮结束前就
        提交了，用提交时间会让"上一轮正常结束"被误判成"中断之后又跑完过回合"。
        """
        job["_turn_sid"] = self.session_id
        job["_turn_record"] = self.mon.turn_ledger.begin(self.session_id, {
            "cwd": self.cwd, "started_at": util.now_ts(),
            "prompt": job.get("text") or "", "approval": self.approval,
            "effort": self.effort, "model": self.process_model, "hosted_id": self.hid})

    def _finish_turn(self, job):
        """这一轮有了终态（或根本没能开始）：销掉登记。调用者持有 ready。

        只在拿到终态的两条路上调用。进程退出、控制失败这类"被切断"的地方不清：
        回合就是在那里没跑完的，记录要留给下次启动。
        """
        sid = job.pop("_turn_sid", None)
        if sid:
            self.mon.turn_ledger.finish(sid, expected=job.pop("_turn_record"))

    def _restore_resume_source_locked(self, job=None):
        """把被打断的记录放回登记表；调用者持有 ready。

        续跑的记录在续跑消息真正写进命令行之前都算"没交接出去"：这之前进程退出
        （不带 job 调用），或这条消息收尾——写失败、被取消、被接管（带 job 调用，
        只在它就是续跑消息、且还没写进去时才放回）。写进去之后来源已清空，直接返回。
        放回之后新的登记（例如接管的那一轮）照常覆盖它。
        """
        source = self.resume_source
        if not source:
            return
        if job is not None and (job.get("id") != self.resume_job_id
                                or job.get("_written")):
            return
        self.resume_source = None
        self.mon.turn_ledger.restore_if_absent(source["sid"], source["rec"])

    def _next_unsent_locked(self):
        """下一个还没领取的消息；调用者持有 ready。"""
        for item in self.pending:
            if not item[1].get("_claimed"):
                return item
        return None

    def _pending_has_locked(self, job):
        return any(item[1] is job for item in self.pending)

    def _job_by_uuid_locked(self, command_uuid):
        if not command_uuid:
            return None
        for _, job, _ in self.pending:
            if job.get("command_uuid") == command_uuid:
                return job
        return self.awaiting_result.get(command_uuid) if isinstance(command_uuid, str) else None

    def _remember_resolved_locked(self, job):
        """记录已在本地收尾的 command uuid，过滤随后到达的 lifecycle 噪声。"""
        cu = job.get("command_uuid")
        if not cu or cu in self.resolved_command_set:
            return
        self.resolved_command_set.add(cu)
        self.resolved_commands.append(cu)
        while len(self.resolved_commands) > self.max_resolved_commands:
            self.resolved_command_set.discard(self.resolved_commands.popleft())

    def _consume_resolved_locked(self, command_uuid):
        if not command_uuid or command_uuid not in self.resolved_command_set:
            return False
        self.resolved_command_set.discard(command_uuid)
        try:
            self.resolved_commands.remove(command_uuid)
        except ValueError:
            pass
        return True

    def queued_count(self):
        with self.ready:
            return sum(1 for _, job, _ in self.pending if job is not self.current)

    def _read_frames(self):
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("{"):        # 跳过 [claude-code:...] 之类的非 JSON 行
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            self._maybe_switch_after_reset(obj)
            typ = obj.get("type")
            if typ == "control_response":
                response = obj.get("response") or {}
                with self.ready:
                    waiter = self.control_waiters.get(response.get("request_id"))
                    if waiter:
                        if response.get("subtype") == "success":
                            waiter["response"] = response.get("response") or {}
                        else:
                            waiter["error"] = response.get("error") or "Claude 返回未知控制响应"
                        waiter["event"].set()
            elif typ == "control_request":
                if (obj.get("request") or {}).get("subtype") == "can_use_tool":
                    self._on_can_use_tool(obj)
            elif typ == "control_cancel_request":
                with self.mon.lock:
                    inter = self.mon.interactions.get(obj.get("request_id"))
                if inter:
                    inter.skip_response = True
                    inter.resolve("deny", reason="请求已被 Claude 取消", state="cancelled")
            elif typ == "system" and obj.get("subtype") == "init":
                mode = obj.get("permissionMode")
                if isinstance(mode, str):
                    # 启动时的初始模式只记录不回写档位：那是用户设置的默认模式，不是变化
                    with self.ready:
                        self.cli_permission_mode = mode
                self._update_fast_mode(obj)
                self._on_init(obj.get("session_id"), obj)
            elif typ == "system" and obj.get("subtype") == "status":
                self._on_permission_status(obj)
            elif typ == "system" and obj.get("subtype") == "api_retry":
                retry = {"attempt": obj.get("attempt"),
                         "max_retries": obj.get("max_retries"),
                         "error_status": obj.get("error_status"),
                         "error": _mask_error_value(obj.get("error")),
                         "ts": util.now_ts()}
                # /hosted/list 与详情直接投影这条记录：错误文本先打码
                with self.ready:
                    self.last_api_retry = retry
                # 事件里带上归一化后的 text/kind：网页无需再猜是网络、限流还是服务端
                self._emit_session_event("hosted_api_retry", {
                    "hosted": self.hid, **retry,
                    **util.api_error_fields({
                        "error": retry.get("error"),
                        "error_status": retry.get("error_status"),
                        "attempt": retry.get("attempt"),
                        "max_retries": retry.get("max_retries"),
                    })})
            elif typ == "system" and obj.get("subtype") == "turn_preempted":
                self._on_turn_preempted(obj)
            elif typ == "system" and obj.get("subtype") == "task_started":
                self._on_task_started(obj)
            elif typ == "system" and obj.get("subtype") in ("task_updated", "task_notification"):
                self._on_task_update(obj)
            elif (config.DEBUG_TASK_FRAMES and typ == "system"
                  and obj.get("subtype") in ("task_progress", "background_tasks_changed")):
                # 探针：确认命令行是否在 stdout 发这两种后台任务帧（命令执行期间没有逐条
                # 输出的帧，输出靠跟读任务输出文件）。task_started / task_updated /
                # task_notification 已经接入实时输出，不再打探针
                patch = obj.get("patch") if isinstance(obj.get("patch"), dict) else {}
                util.safe_log(f"[probe] {self.hid} system/{obj.get('subtype')} "
                      f"task={obj.get('task_id') or obj.get('tool_use_id')} "
                      f"status={obj.get('status') or patch.get('status')}")
            elif typ == "rate_limit_event":
                self._on_rate_limit(obj)
            elif typ == "conversation_reset":
                self._on_conversation_reset(obj)
            elif typ == "command_lifecycle":
                self._on_lifecycle(obj)
            elif typ == "stream_event":
                self._on_stream_event(obj)
            elif typ == "assistant" and not obj.get("parent_tool_use_id"):
                # 完整 assistant 帧说明该段内容已成形；含工具调用时清掉流式文本预览，
                # 兼容不发 content_block_start 的旧版 CLI。thinking/tool 预览保留，
                # 由前端在转录落盘后按 tool_use_id / 文本对账移除。
                content = (obj.get("message") or {}).get("content")
                if isinstance(content, list) and any(
                        isinstance(b, dict) and b.get("type") == "tool_use"
                        for b in content):
                    self._clear_stream_text()
            elif typ == "result":
                self._update_fast_mode(obj)
                self._on_result(obj)

    def _read_out(self):
        try:
            self._read_frames()
        except Exception as exc:
            # 接收线程异常退出后，不能再接单或让控制请求无限等下去。
            with self.ready:
                self.stopping = True
                self.ready.notify_all()
            util.safe_log(f"[hosted] {self.hid} 接收线程失败: {exc}")
            try:
                self.proc.terminate()
            except OSError:
                pass
        with self.ready:
            self.stopping = True
            self.ready.notify_all()
            completed = list(self.awaiting_result.values())
        # stdout 已经结束，等不到更多回复；已有 completed 的按终态收尾。
        for job in completed:
            self._finish_job(job, "completed")
        rc = self.proc.wait()
        self._cleanup_env_settings()
        with self.write_lock:
            # 等最后一次用户帧提交 _written，再判断续跑消息是否交接成功。
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
        if self.stderr_thread and self.stderr_thread is not threading.current_thread():
            self.stderr_thread.join(timeout=1)
        try:
            if self.proc.stdout and not self.proc.stdout.closed:
                self.proc.stdout.close()
        except (OSError, ValueError):
            pass
        with self.ready:
            self.exited_at = util.now_ts()
            self.status, self.returncode = "exited", rc
            self.processing = False
            self.interrupting = False
            self.interrupt_target = None
            self._set_stream_text_locked("")
            self.stream_job = None
            self._reset_stream_parts_locked()
            dead = []
            for job in ([self.current] if self.current else []) + [j for _, j, _ in self.pending]:
                if all(job is not seen for seen in dead):
                    dead.append(job)
            self.current = None
            self.pending.clear()
            tail = " | ".join(list(self.stderr_tail)[-3:])
            for waiter in self.control_waiters.values():
                waiter["error"] = "claude 进程已退出"
                waiter["event"].set()
            for job in dead:
                if not job.get("_written"):
                    self._finish_turn(job)
                self._settle_fast_intent_locked(job)
                self.mon._terminal_job_locked(job, "failed",
                    error=job["error"] or f"claude 进程已退出 (code {rc}) {tail}")
            # 续跑提示还没写进命令行进程就没了：被打断的记录放回去（写进去之后来源已清空）
            self._restore_resume_source_locked()
            self.ready.notify_all()
        self.tool_tasks.stop()
        self.mon.queue_changed(self.session_id)
        util.safe_log(f"[hosted] {self.hid} 退出 code={rc} 会话={self.session_id}"
              + (f" stderr: {tail}" if tail else ""))
        # 进程已退出：唤醒所有等待审批的线程，避免永久阻塞
        with self.mon.lock:
            waiting = [i for i in self.mon.interactions.values() if i.hosted_id == self.hid]
        for inter in waiting:
            inter.skip_response = True
            inter.resolve("deny", reason="托管进程已退出", state="cancelled")
        sess = self._sess()
        if sess:
            self.mon.emit(sess, "hosted_exited", {"hosted": self.hid, "returncode": rc})

    def _read_err(self):
        try:
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                # 跨行的私钥必须整段隐藏：遮罩跟着 stderr 连续输入走，
                # 不能逐行独立打码（payload 行单独看没有任何特征）
                self._stderr_buf += self._stderr_mask.feed(line + "\n")
                while "\n" in self._stderr_buf:
                    part, self._stderr_buf = self._stderr_buf.split("\n", 1)
                    self.stderr_tail.append(part)
            self._stderr_buf += self._stderr_mask.finish()
            if self._stderr_buf:
                self.stderr_tail.append(self._stderr_buf)
                self._stderr_buf = ""
        finally:
            try:
                self.proc.stderr.close()
            except (OSError, ValueError):
                pass

    def _on_init(self, sid, init_obj=None):
        if not sid:
            return
        names, seen = [], set()
        for item in (init_obj or {}).get("slash_commands") or []:
            if not isinstance(item, str):
                continue
            name = item.strip().lstrip("/")
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        with self.ready:
            self.commands = sorted(names)
            init_model = (init_obj or {}).get("model")
            if isinstance(init_model, str) and init_model.strip():
                self.init_model = init_model
            if isinstance(init_obj, dict) and "effort" in init_obj:
                effort = init_obj.get("effort")
                self.applied_effort = effort if effort in EFFORT_LEVELS else None
                self.applied_effort_known = True
            old = self.session_id
            self.session_id = sid
            if old and old != sid and not self.resume_id:
                util.safe_log(f"[hosted] {self.hid} session id 不一致: 预生成 {old}, init {sid}")
            job = self.current
            if old and old != sid and job is not None and job.get("_turn_sid") == old:
                # 预生成的 id 与命令行实际分配的不一致：正在执行的回合改登记在真实 id 下，
                # 否则这条记录谁也认不出（首轮在 init 之前就已领取并登记）
                self.mon.turn_ledger.discard(old, expected=job["_turn_record"])
                self._register_turn_locked(job)
            with self.mon.lock:
                self.mon.hosted_by_sid[sid] = self
                if self.resume_id:
                    self.mon.hosted_by_sid[self.resume_id] = self
                if old and old != sid:
                    # resume 会话即使 init 换了 sid（如 CLI 分配新 id）也保留原 id 的路由，
                    # 只清理新会话预生成 id 的映射
                    if old != self.resume_id and self.mon.hosted_by_sid.get(old) is self:
                        self.mon.hosted_by_sid.pop(old, None)
                    for inter in self.mon.interactions.values():
                        if inter.hosted_id == self.hid:
                            inter.session_id = sid
                for job in self.mon.jobs.values():
                    if job.get("_owner") is self:
                        job["session"] = sid
        if self.selected_model is not None:
            try:
                self.mon.preferences.bind(sid, self.selected_model)
            except ValueError:
                pass
        if self.selected_profile is not None:
            try:
                self.mon.profiles.bind(sid, self.selected_profile)
            except ValueError:
                pass
        if self.effort is not None:
            try:
                self.mon.efforts.bind(sid, self.effort)
            except ValueError:
                pass
        if self._approval_arg not in (None, "full"):
            # 新建对话框里选的非默认审批档记成会话偏好：否则详情的下拉显示默认值，
            # 进程退出后重新托管还会悄悄回到全部允许
            try:
                self.mon.approvals.bind(sid, self.approval)
            except ValueError:
                pass
        self._schedule_settings_refresh()

    def _emit_session_event(self, kind, data, transient=False):
        sess = self._sess()
        if sess:
            self.mon.emit(sess, kind, data, transient=transient)

    # CLI 会在回合过程中发送 queued/started/running 等非终态；
    # 只有以下状态才结束这一轮。
    LIFECYCLE_TERMINAL = {"completed", "cancelled", "discarded", "refused", "dropped"}

    def _on_lifecycle(self, obj):
        state = obj.get("state")
        cu = obj.get("command_uuid")
        with self.ready:
            self.lifecycle_seen = True
            job = self._job_by_uuid_locked(cu)
            if job is None and cu in self.resolved_command_set:
                if state in self.LIFECYCLE_TERMINAL:
                    self._consume_resolved_locked(cu)
                return
            if job is not None and job.get("_terminal_state"):
                return  # 已 completed，只收 result，不再响应重复的 started/终态
            if state not in self.LIFECYCLE_TERMINAL:
                if job is not None and state in ("started", "running"):
                    job["status"] = "running"
                    if self.current is None and not job.get("_turn_owner"):
                        self._start_turn_locked(job)
                    elif self.current is not None:
                        # 首条还在执行时开始的追发属于这一轮，不能另发完成通知。
                        job.setdefault("_turn_owner", self.current["id"])
                return
            if job is not None:
                job["_terminal_state"] = state
                owner = job is self.current
                wait = state == "completed" and not job.get("_result_seen")
                if wait:
                    final_text = self._final_text_locked(job)
                    final_revision = self.stream_revision
                    self.awaiting_result[cu] = job
                    self.pending = deque(it for it in self.pending if it[1] is not job)
                    self._release_turn_locked(job)
        if job is None:
            self._emit_session_event("hosted_foreign_turn",
                                     {"hosted": self.hid, "state": state})
        elif wait:
            # 最终文本在释放时发，不能让迟到 result 把上一轮文本写回新回合。
            if final_text:
                self._emit_session_event("turn_delta", {
                    "hosted": self.hid, "job": job["id"], "text": final_text,
                    "revision": final_revision}, transient=True)
            # 生命周期与回复是两个信号；等待期间不占队列、不参与中断。
            threading.Timer(3.0, lambda: self._finish_job(job, state, notify=owner)).start()
        else:
            self._finish_job(job, state, notify=owner)

    def _on_rate_limit(self, obj):
        info = obj.get("rate_limit_info")
        if not isinstance(info, dict):
            info = {}
        record = {
            "status": info.get("status"),
            "resets_at": info.get("resets_at"),
            "rate_limit_type": info.get("rate_limit_type"),
            "utilization": info.get("utilization"),
            "overage_status": info.get("overage_status"),
            "at": util.now_ts(),
        }
        with self.ready:
            self.last_rate_limit = record
        self._emit_session_event("hosted_rate_limit", {"hosted": self.hid, **record})
        util.safe_log(f"[hosted] {self.hid} rate_limit status={record['status']} "
              f"resets_at={record['resets_at']}")

    def _update_fast_mode(self, obj):
        """跟踪 CLI 在 system/init 与 result 帧上报的 fast 状态。

        state 是三值闭合集合（off/cooldown/on）；reason 是开放集合
        （sdk_opt_in_required / model_not_allowed / preference / …），未知值原样
        保留供前端展示。开关本身（self.fast_mode）由 set_fast 记录意图——
        state 混入了模型支持与账号可用性，不能当开关用（例如模型不支持时
        /fast on 成功但 state 仍为 off）。
        """
        if not isinstance(obj, dict) or "fast_mode_state" not in obj:
            return
        state = obj.get("fast_mode_state")
        state = state if state in ("off", "cooldown", "on") else None
        reason = obj.get("fast_mode_disabled_reason")
        reason = reason if isinstance(reason, str) else None
        with self.ready:
            changed = ((self.fast_mode_state, self.fast_mode_reason)
                       != (state, reason))
            self.fast_mode_state, self.fast_mode_reason = state, reason
        if changed:
            self._emit_session_event("hosted_fast_mode",
                                     {"hosted": self.hid,
                                      "fast_mode_state": state,
                                      "fast_mode_disabled_reason": reason})

    def _on_conversation_reset(self, obj):
        record = {"new_conversation_id": obj.get("new_conversation_id"),
                  "from": self.session_id,
                  "resume_from": self.resume_id,
                  "at": util.now_ts()}
        with self.ready:
            self.last_conversation_reset = record
            self._reset_stream_parts_locked()
            # 新会话的 session_id 不在 reset 帧里，等下一帧带 session_id 时迁移
            self.pending_conversation_reset = record
        self._emit_session_event("hosted_conversation_reset",
                                 {"hosted": self.hid, **record})
        util.safe_log(f"[hosted] {self.hid} conversation_reset "
              f"new={record['new_conversation_id']}")

    def _maybe_switch_after_reset(self, obj):
        """conversation_reset 之后，用下一帧真实的 session_id 完成会话迁移。"""
        with self.ready:
            pending = self.pending_conversation_reset
            if not pending:
                return
            if obj.get("parent_tool_use_id"):
                return
            sid = obj.get("session_id")
            if not isinstance(sid, str) or not sid or sid == self.session_id:
                return
            old, old_resume = self.session_id, self.resume_id
            self.pending_conversation_reset = None
            self.session_id = sid
            self.resume_id = sid
            self.last_conversation_reset = dict(
                self.last_conversation_reset or {}, session_id=sid)
        old_ids = {x for x in (old, old_resume) if x and x != sid}
        with self.mon.lock:
            old_sess = self.mon.by_sid(old)
            self.mon.hosted_by_sid[sid] = self
            for old_id in old_ids:
                if self.mon.hosted_by_sid.get(old_id) is self:
                    self.mon.hosted_by_sid.pop(old_id, None)
            for inter in self.mon.interactions.values():
                if inter.hosted_id == self.hid:
                    inter.session_id = sid
            for job in self.mon.jobs.values():
                if job.get("_owner") is self:
                    job["session"] = sid
        for binder, value in ((self.mon.preferences, self.selected_model),
                              (self.mon.profiles, self.selected_profile),
                              (self.mon.efforts, self.effort),
                              (self.mon.approvals, self.approval)):
            if value is not None:
                try:
                    binder.bind(sid, value)
                except ValueError:
                    pass
        if old_sess:
            self.mon.emit(old_sess, "hosted_session_switched", {
                "hosted": self.hid, "from": old, "to": sid,
                "reason": "conversation_reset"})
        self.mon.queue_changed(old)
        self.mon.queue_changed(sid)
        util.safe_log(f"[hosted] {self.hid} 会话已重置 {old} -> {sid}")

    def _on_turn_preempted(self, obj):
        """CLI 为让新消息立刻执行而停掉了当前回合：标记被接管的 job，
        让随后到达的 cancelled 生命周期按“已被后续消息接管”收尾，而不是报中断失败。"""
        uuids = obj.get("preempted_message_uuids")
        if not isinstance(uuids, list):
            uuids = []
        with self.ready:
            for cu in uuids:
                job = self._job_by_uuid_locked(cu)
                if job is not None:
                    job["_preempted"] = True
            if not uuids and self.current is not None:
                self.current["_preempted"] = True
            # 只有被接管的正是当前回合时才清空聚合：已完成回合的迟到 preempt 帧
            # 不能清掉下一轮正在输出的文本
            cleared = self.current is not None and self.current.get("_preempted")
            job = revision = None
            if cleared:
                self._stream_closed = True
                self._reset_stream_parts_locked()
                self._set_stream_text_locked("")
                job = self.current
                revision = self.stream_revision
                self._last_delta_revision = revision
        if job is not None:
            self._emit_session_event("turn_delta", {
                "hosted": self.hid, "job": job.get("id"), "text": "",
                "revision": revision}, transient=True)

    def _on_result(self, obj):
        uuid_list = obj.get("user_message_uuids")
        single = obj.get("user_message_uuid")
        with self.ready:
            jobs = []
            if isinstance(uuid_list, list) and uuid_list:
                for cu in uuid_list:
                    job = self._job_by_uuid_locked(cu)
                    if job is not None and not any(job is seen for seen in jobs):
                        jobs.append(job)
            elif isinstance(single, str):
                job = self._job_by_uuid_locked(single)
                if job is not None:
                    # 批量消息的旧字段只带最后一个 uuid；只补已知同轮的首条，
                    # 迟到的旧回合结果绝不能把新的 current 一并收走。
                    owner_id = job.get("_turn_owner")
                    if owner_id and owner_id != job["id"]:
                        owner = (self.current if self.current and self.current["id"] == owner_id
                                 else next((j for j in self.awaiting_result.values()
                                            if j["id"] == owner_id), None))
                        if owner is not None:
                            jobs.append(owner)
                    jobs.append(job)
            elif "user_message_uuid" not in obj and "user_message_uuids" not in obj:
                # 极旧 CLI 完全没有 uuid 字段，按提交顺序消费已交给命令行的消息。
                candidates = list(self.awaiting_result.values()) + [
                    j for _, j, _ in self.pending if j.get("_written") or j.get("_writing")]
                nxt = min((j for j in candidates if not j.get("_result_seen")),
                          key=lambda j: j["_seq"], default=None)
                if nxt is not None:
                    jobs.append(nxt)
            if not jobs:
                return
            owner = next((j for j in jobs if j is self.current), jobs[0])
            owner_id = owner.get("_turn_owner", owner["id"])
            jobs = [j for j in jobs if not j.get("_result_seen")]
            for job in jobs:
                job["_turn_owner"] = owner_id
                job["result"] = obj.get("result")
                job["result_session_id"] = obj.get("session_id")
                job["cost_usd"] = obj.get("total_cost_usd")
                job["result_is_error"] = bool(obj.get("is_error"))
                job["terminal_reason"] = obj.get("terminal_reason")
                job["api_error_status"] = obj.get("api_error_status")
                job["_result_seen"] = True
                if obj.get("is_error"):
                    job["error"] = util.result_error_text(obj, "error")
            snapshot = [(job, job.get("_terminal_state"), job["id"] == owner_id,
                         bool(job.get("_preempted"))) for job in jobs]
        for job, terminal, is_owner, preempted in snapshot:
            if terminal:
                self._finish_job(job, terminal, notify=is_owner)
            else:
                # 被后续消息接管的回合即使只收到 result，也按取消路径收尾（显示为已接管）
                fallback = "cancelled" if preempted else "completed"
                threading.Timer(
                    3.0, lambda j=job, n=is_owner, s=fallback: self._finish_job(
                        j, s, notify=n)).start()

    def _finish_job(self, job, terminal_state, notify=True):
        with self.ready:
            if job.get("finished_at") is not None:
                return
            # 优先采信已收到的终态；较早装上的中断或 result 兜底定时器可能更晚触发。
            terminal_state = job.get("_terminal_state", terminal_state)
            notify = notify and job.get("_turn_owner", job["id"]) == job["id"]
            if job.get("_preempted") and terminal_state in ("completed", "cancelled"):
                # 被后续消息接管：不是用户取消，也不是失败
                status, error = "done", None
                job["result"] = job.get("result") or "已被后续消息接管"
            elif terminal_state == "completed":
                status = "failed" if job.get("result_is_error") else "done"
                error = job.get("error")
            elif terminal_state == "cancelled":
                status, error = "cancelled", job.get("error") or "已中断"
            else:
                status, error = "failed", job.get("error") or f"command {terminal_state}"
            # fast 切换命令：正常跑完且 CLI 没有回 unavailable 才算执行成功
            self._settle_fast_intent_locked(
                job, executed=(status == "done" and not job.get("_preempted")
                               and not str(job.get("result") or "")
                               .startswith("Fast mode unavailable")))
            self.mon._terminal_job_locked(job, status, error=error)
            self.pending = deque(item for item in self.pending if item[1] is not job)
            self.awaiting_result.pop(job.get("command_uuid"), None)
            final_text = self._final_text_locked(job)
            final_revision = self.stream_revision
            self._release_turn_locked(job)
            # 续跑消息在写进命令行之前就有了终态（写失败、被取消、被接管）：旧记录放回去，
            # 不论它是否已被领取——握手完成前取消排队中的续跑消息时它还不是当前回合。
            # 已经写进去的不放：那时销掉的是新回合自己的登记
            self._restore_resume_source_locked(job)
            if notify:
                self.turns += 1
        self.mon.queue_changed(job["session"])
        # 回合结束：这一轮还没收到结束帧的命令不再跟读（进程退出那条路由 tool_tasks.stop 收）
        self.tool_tasks.drop_job(job.get("id"))
        if not notify:
            return
        util.safe_log(f"[hosted] {self.hid} 第 {self.turns} 轮 {status} job={job.get('id')}"
              + (" 失败: " + error if error else ""))
        if final_text:
            self._emit_session_event("turn_delta", {
                "hosted": self.hid, "job": job.get("id"), "text": final_text,
                "revision": final_revision}, transient=True)
        self._emit_session_event("hosted_turn_done", {
            "hosted": self.hid, "job": job.get("id"), "status": status,
            "result": clip(job.get("result") or "", 300),
            "cost_usd": job.get("cost_usd"),
            "result_session_id": job.get("result_session_id"),
            "duration": (max(0, job["finished_at"] - job["started_at"])
                         if job.get("finished_at") and job.get("started_at") else None),
            "is_error": job.get("result_is_error", False),
            "terminal_reason": job.get("terminal_reason"),
            "api_error_status": job.get("api_error_status")})

    def _on_stream_event(self, obj):
        # 子代理（sidechain）的流事件不属于主对话预览
        if obj.get("parent_tool_use_id"):
            return
        event = obj.get("event")
        if not isinstance(event, dict):
            return
        etype = event.get("type")
        if etype == "message_start":
            message = event.get("message")
            msg_id = message.get("id") if isinstance(message, dict) else ""
            with self.ready:
                if self._stream_job_locked() is None:
                    return
                # 新消息开始：上一条消息若没收到 stop，先把它未判定的正文尾巴收口，
                # 占位符要落在旧消息末尾，不能拼到新消息文本后面
                self._finalize_text_blocks_locked()
                self.stream_msg_id = msg_id if isinstance(msg_id, str) else ""
                self.stream_index = {}
            return
        if etype == "content_block_start":
            block = event.get("content_block")
            if not isinstance(block, dict):
                return
            btype = block.get("type")
            if btype == "tool_use":
                # 模型开始调用工具：上一段流式文本已经作为 assistant 消息落盘，
                # 清掉临时气泡，否则网页会一直停在“助手正在输入…”的旧文本上
                self._clear_stream_text()
            if btype == "text":
                self._start_text_block(event.get("index"), block)
            elif btype in ("tool_use", "thinking"):
                self._start_stream_block(event.get("index"), block)
            return
        if etype == "content_block_delta":
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return
            dtype = delta.get("type")
            if dtype == "text_delta":
                self._append_text(event.get("index"), delta.get("text"))
            elif dtype == "thinking_delta":
                self._append_thinking(event.get("index"),
                                      delta.get("thinking") or delta.get("text") or "")
            elif dtype == "input_json_delta":
                self._append_input_json(event.get("index"),
                                        delta.get("partial_json") or "")
            return
        if etype == "content_block_stop":
            self._finish_stream_block(event.get("index"))

    def _start_text_block(self, index, block):
        """独立的正文块：每块自己的遮罩，块结束时把未判定的候选前缀收口。"""
        with self.ready:
            if self._stream_closed:
                return
            state = self._ensure_text_block_locked(index)
            initial = block.get("text") if state is not None else None
            if not isinstance(initial, str):
                initial = ""
        if initial:
            self._append_text(index, initial)

    def _ensure_text_block_locked(self, index):
        """当前 index 的正文块；没有就建一个（旧版/合成帧不一定发 block_start）。"""
        job = self._stream_job_locked()
        if job is None:
            return None
        bid = self.stream_index.get(index)
        state = self.stream_blocks.get(bid) if bid else None
        if state is not None and state.get("kind") == "text" and not state.get("done"):
            return state
        bid = f"{self.stream_msg_id or job.get('id') or 'm'}:text:{index}"
        state = self.stream_blocks.get(bid)
        if state is None or state.get("done"):
            state = self.stream_blocks[bid] = {
                "id": bid, "kind": "text", "index": index, "mask": StreamMask(),
                "text": "", "started_mono": time.monotonic(), "done": False,
            }
        self.stream_index[index] = bid
        return state

    def _append_text(self, index, text):
        if not isinstance(text, str) or not text:
            return
        with self.ready:
            job = self.current
            if job is None or self.stream_job is not job or self._stream_closed:
                return
            state = self._ensure_text_block_locked(index)
            if state is None:
                return
            shown = state["mask"].feed(text)
            if shown:
                state["text"] = state.get("text", "") + shown
                self._set_stream_text_locked(self.stream_text + shown)
            now = util.now_ts()
            should_emit = (self.stream_revision > self._last_delta_revision
                           and now - self.last_delta_emit >= 0.08)
            full_text = self.stream_text
            revision = self.stream_revision
            if should_emit:
                self.last_delta_emit = now
                self._last_delta_revision = revision
        if should_emit:
            self._emit_session_event("turn_delta", {
                "hosted": self.hid, "job": job.get("id"), "text": full_text,
                "revision": revision}, transient=True)

    def _final_text_locked(self, job):
        """回合结束时的最终流式文本：先把未收口的正文块打码收尾。"""
        if self.stream_job is not job:
            return ""
        self._finalize_text_blocks_locked()
        return self.stream_text

    def _finalize_text_blocks_locked(self):
        """回合收尾：把还没收到 stop 的正文块遮罩收口（未判定前缀只出占位）。"""
        for bid, state in list(self.stream_blocks.items()):
            if state.get("kind") != "text" or state.get("done"):
                continue
            state["done"] = True
            tail = state["mask"].finish()
            if self.stream_index.get(state.get("index")) == bid:
                self.stream_index.pop(state.get("index"), None)
            self.stream_blocks.pop(bid, None)
            if tail:
                self._set_stream_text_locked(self.stream_text + tail)

    def _stream_job_locked(self):
        """当前 stream_job（调用方需持有 self.ready）；没有活动回合时返回 None。"""
        job = self.current
        return job if job is not None and self.stream_job is job else None

    def _reset_stream_parts_locked(self):
        self.stream_blocks.clear()
        self.stream_index.clear()
        self.stream_msg_id = ""
        self.last_part_emit = 0.0

    def _emit_stream_part(self, data):
        """预览块事件带实例内单调递增的 revision；前端按版本对账，不按长度。"""
        with self.ready:
            self.part_revision += 1
            data["revision"] = self.part_revision
        self._emit_session_event("stream_part", data, transient=True)

    def _start_stream_block(self, index, block):
        """登记 thinking / tool_use 预览块并发 start；前端按 id 幂等处理。"""
        kind = "tool" if block.get("type") == "tool_use" else "thinking"
        with self.ready:
            job = self._stream_job_locked()
            if job is None:
                return
            tool_use_id = block.get("id") if kind == "tool" else None
            if kind == "tool" and isinstance(tool_use_id, str) and tool_use_id:
                bid = tool_use_id
            else:
                bid = f"{self.stream_msg_id or job.get('id') or 'm'}:{index}"
                # 旧版 CLI 可能没有 message_start，多个 message 的 index 会重复；
                # 已结束/类型不同的块继续沿用会让后一段思考丢失，改用新 id
                existing = self.stream_blocks.get(bid)
                if existing is not None and (existing["done"]
                                             or existing["kind"] != kind):
                    n = 2
                    while f"{bid}#{n}" in self.stream_blocks:
                        n += 1
                    bid = f"{bid}#{n}"
            state = self.stream_blocks.get(bid)
            if state is None:
                initial_input = block.get("input") if kind == "tool" else None
                state = self.stream_blocks[bid] = {
                    "id": bid, "kind": kind, "index": index,
                    "name": block.get("name") if kind == "tool" else "",
                    "tool_use_id": tool_use_id,
                    "text": "", "partial_json": "",
                    "mask": StreamMask() if kind == "thinking" else None,
                    "initial_input": initial_input if isinstance(initial_input, dict) else None,
                    "started_mono": time.monotonic(),
                    "done": False, "truncated": False,
                }
                if kind == "thinking":
                    initial = block.get("thinking") or block.get("text") or ""
                    if isinstance(initial, str) and initial:
                        state["text"] = state["mask"].feed(initial)[: _STREAM_TEXT_LIMIT]
            self.stream_index[index] = bid
        data = {"hosted": self.hid, "job": job.get("id"), "id": bid,
                "kind": kind, "phase": "start"}
        if kind == "tool":
            data["name"] = state["name"]
            data["tool_use_id"] = tool_use_id
        self._emit_stream_part(data)

    def _append_thinking(self, index, text):
        if not text:
            return
        with self.ready:
            job = self._stream_job_locked()
            bid = self.stream_index.get(index)
            state = self.stream_blocks.get(bid) if bid else None
            if job is None or state is None or state["done"] or state["truncated"]:
                return
            if len(state["text"]) >= _STREAM_TEXT_LIMIT:
                state["truncated"] = True
                return
            # 先按连续输入打码，再套预览上限：截断点不会落在候选主体中间
            shown = state["mask"].feed(text)
            state["text"] += shown[:_STREAM_TEXT_LIMIT - len(state["text"])]
            should_emit = util.now_ts() - self.last_part_emit >= 0.08
            full_text = state["text"]
            if should_emit:
                self.last_part_emit = util.now_ts()
        if should_emit:
            self._emit_stream_part({
                "hosted": self.hid, "job": job.get("id"), "id": bid,
                "kind": "thinking", "phase": "delta", "text": full_text})

    def _append_input_json(self, index, chunk):
        # 半截 JSON 只累积不发送：参数完整后再一次性展示（官方 Claude Code 同样做法）
        if not chunk:
            return
        with self.ready:
            job = self._stream_job_locked()
            bid = self.stream_index.get(index)
            state = self.stream_blocks.get(bid) if bid else None
            if job is None or state is None or state["done"] or state["truncated"]:
                return
            if len(state["partial_json"]) + len(chunk) > _STREAM_INPUT_LIMIT:
                state["truncated"] = True
                return
            state["partial_json"] += chunk

    def _finish_stream_block(self, index):
        with self.ready:
            job = self._stream_job_locked()
            bid = self.stream_index.get(index)
            state = self.stream_blocks.get(bid) if bid else None
            if state is None:
                self.stream_index.pop(index, None)   # 只清理已不存在的旧映射
                return
            if job is None or state["done"]:
                return
            if self.stream_index.get(index) == bid:
                self.stream_index.pop(index, None)
            state["done"] = True
            kind = state["kind"]
            if kind == "text":
                # 块结束时未判定的候选前缀只出占位，不并进下一块
                self.stream_blocks.pop(bid, None)
                tail = state["mask"].finish()
                if tail:
                    self._set_stream_text_locked(self.stream_text + tail)
                full_text = self.stream_text
                revision = self.stream_revision
                if revision > self._last_delta_revision:
                    self._last_delta_revision = revision
                else:
                    revision = None
            else:
                full_text = revision = None
            duration_ms = None
            text = ""
            input_data = {}
            input_ok = False
            if kind == "thinking":
                duration_ms = max(
                    0, int((time.monotonic() - state["started_mono"]) * 1000))
                text = state["text"] + state["mask"].finish()
            elif kind == "text":
                pass
            else:
                parsed = None
                if not state["truncated"]:
                    if state["partial_json"]:
                        try:
                            parsed = json.loads(state["partial_json"])
                        except (TypeError, ValueError):
                            parsed = None
                    else:
                        # 旧版 CLI 可能只在 content_block_start 带完整 input
                        parsed = state.get("initial_input")
                if isinstance(parsed, dict):
                    input_data = _tool_input_data(parsed)
                    input_ok = True
        if kind == "text":
            if revision is not None:
                self._emit_session_event("turn_delta", {
                    "hosted": self.hid, "job": job.get("id"),
                    "text": full_text, "revision": revision}, transient=True)
            return
        data = {"hosted": self.hid, "job": job.get("id"), "id": bid,
                "kind": kind, "phase": "done"}
        if kind == "thinking":
            data.update(text=text, duration_ms=duration_ms,
                        truncated=state["truncated"])
        else:
            data.update(name=state["name"], tool_use_id=state["tool_use_id"],
                        input=input_data, input_ok=input_ok,
                        truncated=state["truncated"])
        self._emit_stream_part(data)

    def _clear_stream_text(self):
        """清空当前回合的流式预览（工具轮开始/回合收尾时调用）。"""
        with self.ready:
            job = self.current
            if job is None or self.stream_job is not job:
                return
            has_text = bool(self.stream_text) or any(
                s.get("kind") == "text" for s in self.stream_blocks.values())
            if not has_text:
                return
            for bid, state in list(self.stream_blocks.items()):
                if state.get("kind") == "text":
                    self.stream_blocks.pop(bid, None)
                    if self.stream_index.get(state.get("index")) == bid:
                        self.stream_index.pop(state.get("index"), None)
            self._set_stream_text_locked("")
            revision = self.stream_revision
            self._last_delta_revision = revision
        self._emit_session_event("turn_delta", {
            "hosted": self.hid, "job": job.get("id"), "text": "",
            "revision": revision}, transient=True)

    # ---------- 命令的实时输出 ----------

    def _emit_tool_output(self, data):
        self._emit_session_event("tool_output", {"hosted": self.hid, **data},
                                 transient=True)

    def _on_task_started(self, obj):
        """命令行开始执行一条命令（system/task_started）：登记到跟读器。

        这一帧比工具调用晚两三秒（执行前检查），工具的流式预览块此时已经完整：
        工具名与精简后的参数从那里取。只跟 shell 命令（task_type 缺省或 local_bash）。
        """
        task_id = obj.get("task_id")
        tool_use_id = obj.get("tool_use_id")
        if not (isinstance(task_id, str) and task_id
                and isinstance(tool_use_id, str) and tool_use_id):
            return
        task_type = obj.get("task_type")
        if task_type is not None and task_type != "local_bash":
            return
        with self.ready:
            job_id = self.current.get("id") if self.current else None
            state = self.stream_blocks.get(tool_use_id)
            name, input_data = "", {}
            if state is not None and state.get("kind") == "tool":
                name = state.get("name") or ""
                parsed = None
                if not state.get("truncated"):
                    if state.get("partial_json"):
                        try:
                            parsed = json.loads(state["partial_json"])
                        except (TypeError, ValueError):
                            parsed = None
                    else:
                        # 旧版 CLI 可能只在 content_block_start 带完整 input
                        parsed = state.get("initial_input")
                if not isinstance(parsed, dict):
                    parsed = state.get("initial_input")
                input_data = _tool_input_data(parsed)
        description = obj.get("description")
        # 跟读器有自己的锁：出了 ready 再登记，不在持有 ready 时碰它
        self.tool_tasks.start(task_id, tool_use_id, job_id, name=name,
                              input_data=input_data,
                              description=description if isinstance(description, str) else "",
                              background=bool(obj.get("is_backgrounded")))

    def _on_task_update(self, obj):
        """命令结束的两条路：task_notification 任何状态都算；task_updated 只有非运行状态
        才算（终态 killed/stopped 不一定伴随 task_notification）。"""
        task_id = obj.get("task_id")
        if not (isinstance(task_id, str) and task_id):
            return
        if obj.get("subtype") == "task_notification":
            status = obj.get("status")
            self.tool_tasks.finish(
                task_id, status if isinstance(status, str) and status else "completed")
            return
        patch = obj.get("patch")
        status = patch.get("status") if isinstance(patch, dict) else None
        if isinstance(status, str):
            self.tool_tasks.note_status(task_id, status)

    def live_outputs(self):
        """正在执行的命令的实时输出（详情接口与会话快照用）；每项带 hosted。"""
        return [{"hosted": self.hid, **item} for item in self.tool_tasks.snapshot()]

    # ---------- 权限审批 ----------
    def _on_can_use_tool(self, obj):
        request_id = obj.get("request_id")
        if not request_id:
            return
        request = obj.get("request") or {}
        kind = questions = None
        if request.get("tool_name") == "AskUserQuestion":
            # PreToolUse hook 未生效时的兜底路径：仍按问答卡呈现，
            # 网页才能逐题作答，而不是只能整卡放行/拒绝
            kind = "choice"
            questions = (request.get("input") or {}).get("questions") or []
        inter = Interaction(request_id, self, request,
                            kind=kind, questions=questions)
        # AskUserQuestion 的 can_use_tool 兜底必须真的等用户作答：full 的
        # “自动放行”只适用于权限类请求，替用户回答会把问题静默跳过。
        wait_for_user = self.approval != "full" or kind == "choice"
        with self.mon.lock:
            if request_id in self.mon.interactions:
                return
            if wait_for_user:
                self.mon.interactions[request_id] = inter
        if not wait_for_user:
            # 服务在微秒级自动放行，用户看不到审批卡：既广播事件会让网页对
            # 每次工具调用弹“待审批”通知并响铃（实测 pending→resolved 仅
            # 0.5ms），也不登记到 mon.interactions，避免快照恰好把它渲染成卡。
            inter.resolve("allow", "once", state="allowed")
            self._write_interaction(inter, emit=False)
        else:
            self._emit_session_event("interaction_pending", inter.public())
            threading.Thread(target=self._await_interaction, args=(inter,), daemon=True).start()

    def _await_interaction(self, inter):
        timeout = self.mon.permission_timeout
        inter.event.wait(timeout if timeout and timeout > 0 else None)
        if inter.state == "pending":
            inter.resolve("deny", reason="审批超时，已自动拒绝", state="timed_out")
        self._write_interaction(inter)

    def _write_interaction(self, inter, emit=True):
        if inter.behavior == "allow":
            updated_input = inter.updated_input
            if inter.answers:
                # choice 作答后把 answers 合入工具输入，CLI 才能拿到用户的回答
                updated_input = dict(updated_input)
                updated_input["answers"] = inter.answers
            response = {"behavior": "allow", "updatedInput": updated_input}
            if inter.scope == "always":
                response["updatedPermissions"] = inter.suggestions
        else:
            response = {"behavior": "deny", "message": inter.message or "用户拒绝"}
        payload = {"type": "control_response", "response": {
            "subtype": "success", "request_id": inter.id, "response": response}}
        try:
            with self.write_lock:
                if self.status != "exited" and not inter.skip_response:
                    self._write(payload)
        except (OSError, ValueError):
            if inter.state == "pending":
                inter.state = "cancelled"
        with self.mon.lock:
            self.mon.interactions.pop(inter.id, None)
        if emit:
            self._emit_session_event("interaction_resolved", inter.public())

    def set_approval(self, mode):
        if mode not in APPROVAL_MODES:
            raise ValueError("invalid approval mode")
        cli_mode = CLI_PERMISSION_MODE[mode]
        if cli_mode == "default" and self.owned_cli_mode is None:
            # 询问与全部允许都对应命令行的 default：命令行模式不是服务设的就不发，
            # 不覆盖用户 --claude-args 里的 --permission-mode
            self.approval = mode
            return
        if cli_mode == "default":
            # 服务自己设过命令行模式、现在要切回询问或全部允许：发回用户给的模式，
            # 没给才是 default
            _, user_mode = _arg_index(self.mon.claude_args, "--permission-mode")
            target = user_mode or "default"
        else:
            target = cli_mode
        # 宽限期从发请求前就开始算：命令行的状态帧紧跟着控制响应到达，
        # 可能早于本线程从 _control 返回
        self._status_grace_until = time.time() + _STATUS_GRACE_SECONDS
        self._control("set_permission_mode", mode=target)
        with self.ready:
            self.owned_cli_mode = None if cli_mode == "default" else cli_mode
            self.approval = mode
            self._status_grace_until = time.time() + _STATUS_GRACE_SECONDS

    def _on_permission_status(self, obj):
        """命令行上报权限模式变化（system/status）：把档位同步成命令行实际生效的那一档。"""
        mode = obj.get("permissionMode")
        if not isinstance(mode, str):
            return
        approval = APPROVAL_OF_CLI_MODE.get(mode)
        with self.ready:
            self.cli_permission_mode = mode
            if approval is None or approval == self.approval:
                return
            if time.time() < self._status_grace_until:
                return          # 服务自己刚切换过，这是迟到的旧状态
            if mode == "default" and self.approval in ("ask", "full"):
                return          # 询问与全部允许都对应 default，区别只在服务是否自动放行：保留用户的选择
            previous, self.approval = self.approval, approval
            if self.owned_cli_mode is not None and self.owned_cli_mode != mode:
                self.owned_cli_mode = None      # 命令行自己离开了服务设的模式（如批准计划后退出规划）
        if self.session_id:
            try:
                self.mon.approvals.set(self.session_id, approval)
            except ValueError:
                pass
        self._emit_session_event("hosted_approval", {
            "hosted": self.hid, "approval": approval, "previous": previous,
            "permission_mode": mode})

    def set_effort(self, level):
        """在线切换思考档位；None 回落默认（有 profile 档位时回到 profile 档位）。"""
        if level is not None and level not in EFFORT_LEVELS:
            raise ValueError("invalid effort level")
        target = level if level is not None else self.profile_effort
        if self.alive():
            self._control("apply_flag_settings", settings={"effortLevel": target})
            self.process_effort = target
            self._schedule_settings_refresh()
        self.effort = level

    def set_fast(self, on):
        """切换 fast mode（CLI 的 /fast，会话级）。返回 send 的 (code, resp)。

        开启前先用 apply_flag_settings 重新注入 flagSettings 的 fastMode：
        SDK（stream-json）模式默认 sdk_opt_in_required，且 /fast off 会把
        之前注入的 opt-in 一并清掉，所以每次开启都要先补一次（实测幂等）。
        关闭无需 opt-in，直接发命令。命令经正常消息通道执行，输出是命令
        气泡（"↯ Fast mode ON · model set to `Opus` …"），失败也能在对话里
        看到原因。注意 /fast on 可能把进程模型切到 Opus，process_model
        不会跟着变，后续带模型的发送仍按原记录切换。
        """
        on = bool(on)
        if not self.alive():
            return 409, {"error": "hosted process is not running"}
        if on:
            try:
                self._control("apply_flag_settings", settings={"fastMode": True})
            except (RuntimeError, TimeoutError) as e:
                return 409, {"error": f"fast mode opt-in 失败: {e}"}
        return self._enqueue("/fast on" if on else "/fast off", None, fast=on)

    def _settle_fast_intent_locked(self, job, executed=False):
        """按提交顺序重算：只信最新成功命令与比它更新的在途意图，不依赖收尾顺序。"""
        seq = job.get("_seq")
        if seq not in self._fast_intents:
            return
        intent = self._fast_intents.pop(seq)
        if executed and seq > self._fast_confirmed[0]:
            self._fast_confirmed = (seq, intent)
        confirmed_seq, confirmed = self._fast_confirmed
        latest = next(reversed(self._fast_intents), 0)
        self.fast_mode = self._fast_intents[latest] if latest > confirmed_seq else confirmed

    def _cancel_queued_locked(self, job, *, interrupted=False):
        """调用者持 ready 且已核对可取消性。排队项不计轮数、不发 turn_done。"""
        self._settle_fast_intent_locked(job)
        if job.get("_written"):
            self._remember_resolved_locked(job)
        self.mon._terminal_job_locked(job, "cancelled", error="已中断" if interrupted else None)
        self.pending = deque(it for it in self.pending if it[1] is not job)
        self._restore_resume_source_locked(job)
        self.ready.notify_all()

    def cancel_queued(self, job, sid=None):
        """取消一条尚未开始执行的托管消息（可能已写进 CLI 的命令队列）。"""
        with self.ready:
            if sid is not None and job.get("session") != sid:
                return 404, {"error": "job not found"}
            if job.get("status") == "cancelled":
                return 200, self.mon._job_summary(job)
            if (job is self.current or job.get("_writing") or job.get("status") != "queued"
                    or not self._pending_has_locked(job)):
                return 409, {"error": "job is already claimed or finished"}
            written = bool(job.get("_written"))
            if not written:
                # 必须与上面的检查在同一临界区，不能让发送线程在中间领取它。
                self._cancel_queued_locked(job)
                summary = self.mon._job_summary(job)
        if written:
            # 已经交给 CLI，必须让它把命令从自己的队列里撤掉
            try:
                resp = self._control("cancel_async_message", timeout=10,
                                     message_uuid=job.get("command_uuid"))
            except (RuntimeError, TimeoutError, BrokenPipeError, OSError) as e:
                return 500, {"error": f"取消失败: {e}"}
            if not resp.get("cancelled"):
                return 409, {"error": "job is already claimed or finished"}
            with self.ready:
                if job.get("status") == "cancelled":
                    return 200, self.mon._job_summary(job)
                if (job is self.current or job.get("status") != "queued"
                        or not self._pending_has_locked(job)):
                    return 409, {"error": "job is already claimed or finished"}
                self._cancel_queued_locked(job)
                summary = self.mon._job_summary(job)
        self.mon.queue_changed(job["session"])
        return 200, summary

    def interrupt(self):
        with self.write_lock:
            with self.ready:
                if not self.alive():
                    return 409, {"error": "hosted process is not running"}
                job = self.current
                # 已完成、正在等 result 的消息不在 pending 里，不会被下一轮中断误伤。
                queued = [j for _, j, _ in self.pending if j is not job]
                queued_count = len(queued)
                for queued_job in queued:
                    self._cancel_queued_locked(queued_job, interrupted=True)
                self.interrupt_target = job
                self.interrupting = job is not None
                self._reset_stream_parts_locked()
                self.ready.notify_all()
            with self.mon.lock:
                waiting = [i for i in self.mon.interactions.values() if i.hosted_id == self.hid]
            try:
                self._write({"type": "control_request",
                             "request_id": f"monitor-int-{self.hid}-{int(time.time() * 1000)}",
                             "request": {"subtype": "interrupt", "cancel_queued": True}})
            except (OSError, ValueError) as exc:
                if job:
                    self._finish_job(job, "failed")
                self.mon.queue_changed(self.session_id)
                return 500, {"error": f"中断写入失败: {exc}"}
        self.mon.queue_changed(self.session_id)
        self._emit_session_event("turn_interrupted", {
            "hosted": self.hid, "job": job.get("id") if job else None,
            "queued_cancelled": queued_count})
        for inter in waiting:
            inter.skip_response = True
            inter.resolve("deny", reason="回合已中断", state="cancelled")
        if job:
            threading.Timer(30.0, lambda: self._finish_job(job, "cancelled")).start()
        return 200, {"interrupted": True, "queued_cancelled": True}

    def stop(self, kill=False):
        if self.proc is None or self.status == "exited":
            return
        with self.mon.lock:
            waiting = [i for i in self.mon.interactions.values()
                       if i.hosted_id == self.hid]
        for inter in waiting:
            inter.skip_response = True
            inter.resolve("deny", reason="托管进程正在退出", state="cancelled")
        with self.ready:
            self.stopping = True
            self.ready.notify_all()
            # 当前回合仍让它正常收尾；其余（含已写入 CLI 队列但未开始的）直接作废
            for _, job, _ in self.pending:
                if job is not self.current:
                    self._settle_fast_intent_locked(job)
                    self.mon._terminal_job_locked(
                        job, "failed", error="托管进程退出中，消息未发送")
            self.pending = deque(item for item in self.pending if item[1] is self.current)
        self.mon.queue_changed(self.session_id)
        try:
            if kill:
                self.proc.terminate()
            else:
                # 关闭 stdin = 让它做完当前一轮后正常退出；与 _write 共用
                # write_lock，避免并发写入撞上刚关闭的管道
                with self.write_lock:
                    self.proc.stdin.close()
                self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
        except Exception:
            pass

    def info(self):
        with self.ready:
            current = self.current
            busy = current is not None or self.processing or bool(self.pending)
            queued = sum(1 for _, job, _ in self.pending if job is not current)
            approval = self.approval
            permission_mode = self.cli_permission_mode
            interrupting = self.interrupting
            turns = self.turns
            stream_text = self.stream_text
            stream_revision = self.stream_revision
            streaming = self.stream_job is not None
        return {"hosted_id": self.hid, "session_id": self.session_id, "cwd": self.cwd,
                "profile": self.profile,
                "status": self.status, "pid": self.proc.pid if self.proc else None,
                "busy": busy, "queued": queued,
                "approval": approval, "interrupting": interrupting,
                "permission_mode": permission_mode,
                "current_job": current.get("id") if current else None,
                "stream_text": stream_text, "stream_revision": stream_revision,
                "streaming": streaming,
                "last_api_retry": self.last_api_retry,
                "last_rate_limit": util.active_rate_limit(self.last_rate_limit),
                "fast_mode": self.fast_mode,
                "fast_mode_state": self.fast_mode_state,
                "fast_mode_reason": self.fast_mode_reason,
                "last_conversation_reset": self.last_conversation_reset,
                "live_tasks": self.tool_tasks.count(),
                "needs_rehost": self.needs_rehost,
                "turns": turns, "returncode": self.returncode,
                "started_at": self.started_at, "stderr_tail": list(self.stderr_tail)}
