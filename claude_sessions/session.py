"""Session：单个转录文件的累计解析状态，以及列表/详情的对外投影。"""
import copy
import threading
from collections import Counter, deque

from . import config, usage, util
from .secret_display import mask_text
from .util import project_root


def _mask_text_value(value):
    return mask_text(value) if isinstance(value, str) else value


class Session:
    def __init__(self, sid, path):
        self.id = sid
        self.path = path
        self.cwd = None
        self.title = None            # 最终展示标题（custom-title 优先）
        self.ai_title = None
        self.custom_title = None
        self.model = None
        self.version = None          # Claude Code 版本
        self.git_branch = None
        self.offset = 0
        self.buf = b""
        self.tasks = {}              # taskId -> {id, subject, status}
        self.task_seq = 0
        self.subagents = []          # Agent 工具调用: {type, description, ts, tid, state}
        self.active_agents = set()    # 尚未收到匹配 tool_result 的 Agent tool_use id
        self.tool_uses = Counter()   # 工具名 -> 次数
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
        # 子代理（sidechain）行的用量单独记，tokens 只算主对话
        self.subagent_tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
        # 最近若干个 message.id 及其已计数值：同一消息的多个 content block 行只计一次
        self.usage_seen = usage.UsageSeen()
        # 用量字段版本：新会话直接是当前版本；从没有 usage_v 的旧缓存恢复时为 1，
        # 表示 tokens/assistant_msgs 还是按行累计的旧值，等待后台重算校正
        self.usage_v = config.USAGE_VERSION
        # 轮询线程与重算线程都会写用量字段；锁序只能是 mon.lock -> usage_lock
        self.usage_lock = threading.Lock()
        # 主转录的可计行按"本地日期|模型"的计数桶 -> [input, output, cache_read,
        # cache_creation, messages]，供用量面板汇总；各桶之和恒等于 tokens + subagent_tokens
        # 与 assistant_msgs，随 cache_state 落盘
        self.usage_buckets = {}
        # 独立子代理转录（projects/<proj>/<sid>/subagents/agent-*.jsonl）的用量：
        # 文件名 -> AgentUsage，由父会话的扫描增量跟读；agent_pending 是已登记后台
        # 首读、尚未完成的文件名；agent_checked_at 是上次看子代理目录的时间
        self.agent_usage = {}
        self.agent_pending = set()
        self.agent_checked_at = 0.0
        self.agent_more = False       # 上一轮的读取额度没用完：下一轮接着读（内存态）
        self.user_msgs = 0
        self.assistant_msgs = 0
        self.first_ts = None
        self.first_user = None
        self.last_user = None
        self.last_assistant = None
        self.last_event_ts = 0
        self.last_input_ts = None      # 只由真实用户输入推进
        self.last_turn_end_ts = None   # system/turn_duration
        self.last_reply_ts = None      # 对外的成功水位；同一轮 end_turn 与 turn_duration 只推进一次
        # 助手正常收尾（stop_reason=end_turn 且没有待回传的工具）的时间。托管（SDK）
        # 模式的命令行不写 turn_duration，回合什么时候跑完只有这个信号；随缓存落盘
        self.last_end_turn_ts = None
        self.saw_turn_duration = False
        self.pending_tools = set()     # 主链上尚未回传结果/未结束的 tool_use id
        self.context_tokens = 0        # 最新一条 assistant usage 的上下文大小
        self.compacted_at = None
        self.last_api_error = None     # 最近一次上游 API 错误/重试（system/api_error）
        self.is_subagent = False
        self.parent_id = None
        self.agent_name = None
        self.state = "idle"
        # 当前步骤（等待模型/执行工具/重试等），供网页在长回合中说明"还在做什么"
        self.activity = None
        # 外部 CLI 注册表（~/.claude/sessions/<pid>.json）确认的进程存活状态；
        # seen_live 一旦为真，进程消失后才允许提前判定回合中断
        self.cli_live = False
        self.seen_live = False
        # 批量解析期间保存解析前快照：落盘缓存若在此时发生，必须写入旧状态，
        # 否则重启后会跳过尚未应用完的行
        self.scan_baseline = None
        self.file_stamp = None       # 当前进程上次观察到的 (设备, 文件号, mtime_ns, size)
        self.replay_until = 0        # 初始文件末尾；仅该字节位置之前的完整行是历史
        self.secret_replay_until = 0 # 检测水位独立于事件静音，按文件创建时间确定
        self.backfilling = False     # 回填未追平时不判断中断或销账
        # 正文已交给子进程并行回填、结果还没回来（仅内存态，不随缓存落盘）：
        # 期间轮询线程不读这个文件
        self.remote_pending = False
        # 已经派发过一次：失败后不再派发，由轮询线程解析（避免坏文件每轮重试）
        self.remote_tried = False
        self.recent = deque(maxlen=50)
        self.tail_sample = b""        # 文件末尾 4 KiB，用于校验扫描缓存没有过期

    def cache_state(self):
        """返回可 JSON 序列化的累计状态；offset/buf 由调用方单独保存。"""
        with self.usage_lock:
            usage_state = {"tokens": dict(self.tokens),
                           "subagent_tokens": dict(self.subagent_tokens),
                           "usage_seen": self.usage_seen.to_list(),
                           "agent_usage": usage.AgentUsage.to_list(self.agent_usage),
                           "usage_buckets": usage.buckets_to_list(self.usage_buckets),
                           "usage_v": self.usage_v,
                           "assistant_msgs": self.assistant_msgs}
        return {
            "cwd": self.cwd, "title": self.title, "ai_title": self.ai_title,
            "custom_title": self.custom_title, "model": self.model,
            "version": self.version, "git_branch": self.git_branch,
            "tasks": copy.deepcopy(self.tasks), "task_seq": self.task_seq,
            "subagents": copy.deepcopy(self.subagents),
            "active_agents": sorted(self.active_agents),
            "tool_uses": dict(self.tool_uses),
            "user_msgs": self.user_msgs,
            **usage_state,
            "first_ts": self.first_ts, "first_user": self.first_user,
            "last_user": self.last_user, "last_assistant": self.last_assistant,
            "last_event_ts": self.last_event_ts, "last_input_ts": self.last_input_ts,
            "last_turn_end_ts": self.last_turn_end_ts,
            "last_end_turn_ts": self.last_end_turn_ts,
            "last_reply_ts": self.last_reply_ts,
            "saw_turn_duration": self.saw_turn_duration,
            "pending_tools": sorted(self.pending_tools),
            "context_tokens": self.context_tokens,
            "compacted_at": self.compacted_at,
            "last_api_error": copy.deepcopy(self.last_api_error),
            "agent_name": self.agent_name,
            "state": self.state,
            "activity": copy.deepcopy(self.activity),
        }

    def restore_cache(self, data):
        """从扫描缓存恢复累计状态；只做宽松校验，坏字段回退默认值。"""
        if not isinstance(data, dict):
            return
        for key in ("cwd", "title", "ai_title", "custom_title", "model",
                    "version", "git_branch", "first_user", "last_user",
                    "last_assistant", "agent_name"):
            value = data.get(key)
            if key in ("title", "ai_title", "custom_title",
                       "first_user", "last_user", "last_assistant"):
                # 旧缓存是打码前写入的：恢复时先按展示口径洗一遍，
                # 新缓存已打码，重复处理无副作用
                value = _mask_text_value(value)
            if isinstance(value, str) or value is None:
                setattr(self, key, value)
        for key in ("first_ts", "last_event_ts", "last_input_ts",
                    "last_turn_end_ts", "last_end_turn_ts", "last_reply_ts", "compacted_at"):
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, (int, float)):
                setattr(self, key, value)
            elif value is None and key != "last_event_ts":
                setattr(self, key, None)
        for key in ("user_msgs", "assistant_msgs", "task_seq", "context_tokens"):
            value = data.get(key)
            if isinstance(value, int) and value >= 0:
                setattr(self, key, value)
        self.saw_turn_duration = bool(data.get("saw_turn_duration"))
        state = data.get("state")
        if state in ("working", "idle"):
            self.state = state
        tasks = data.get("tasks")
        if isinstance(tasks, dict):
            self.tasks = {str(k): dict(v) for k, v in tasks.items() if isinstance(v, dict)}
            for task in self.tasks.values():
                for key in ("subject", "description"):
                    if key in task:
                        task[key] = _mask_text_value(task[key])
        subagents = data.get("subagents")
        if isinstance(subagents, list):
            self.subagents = [dict(x) for x in subagents if isinstance(x, dict)]
            # 旧缓存条目没有 tid/state：无法继续配对，一律视为已完成
            for sub in self.subagents:
                if not isinstance(sub.get("state"), str):
                    sub["state"] = "done"
                if not isinstance(sub.get("tid"), str):
                    sub["tid"] = ""
                for key in ("description", "prompt"):
                    if isinstance(sub.get(key), str):
                        sub[key] = mask_text(sub[key])
        self.active_agents = {x for x in (data.get("active_agents") or []) if isinstance(x, str)}
        self.pending_tools = {x for x in (data.get("pending_tools") or []) if isinstance(x, str)}
        tool_uses = data.get("tool_uses")
        if isinstance(tool_uses, dict):
            self.tool_uses = Counter({str(k): v for k, v in tool_uses.items()
                                      if isinstance(v, int)})
        tokens = data.get("tokens")
        if isinstance(tokens, dict):
            self.tokens = {k: tokens.get(k, 0) if isinstance(tokens.get(k, 0), int) else 0
                           for k in ("input", "output", "cache_read", "cache_creation")}
        subagent_tokens = data.get("subagent_tokens")
        if isinstance(subagent_tokens, dict):
            self.subagent_tokens = {
                k: subagent_tokens.get(k, 0) if isinstance(subagent_tokens.get(k, 0), int) else 0
                for k in usage.CHANNELS}
        self.usage_seen = usage.UsageSeen.from_list(data.get("usage_seen"))
        self.agent_usage = usage.AgentUsage.from_list(data.get("agent_usage"))
        # 旧缓存条目没有桶：恢复成空的，等后台重算补出来
        self.usage_buckets = usage.buckets_from_list(data.get("usage_buckets"))
        # 只有缓存里明确是当前版本才算新口径；旧条目（没有 usage_v）标记为 1，
        # tokens/assistant_msgs 仍是按行累计的旧值，由后台重算校正
        self.usage_v = config.USAGE_VERSION if data.get("usage_v") == config.USAGE_VERSION else 1
        if self.usage_v != config.USAGE_VERSION:
            # 旧版本的条目会被整份重算：落盘的 usage_seen 记的是重算区域末尾的消息，
            # 不是重启后轮询线程新计的那一半。留着会被 merge_tail 当成跨缓存边界的
            # 消息从重算值里扣掉；清空后与最旧的条目走同一条流程（跨边界的那条在
            # 重启后被当成新消息计一次，再由 carried 扣回）
            self.usage_seen = usage.UsageSeen()
        error = data.get("last_api_error")
        self.last_api_error = dict(error) if isinstance(error, dict) else None
        if self.last_api_error is not None and isinstance(
                self.last_api_error.get("text"), str):
            self.last_api_error["text"] = mask_text(self.last_api_error["text"])
        activity = data.get("activity")
        self.activity = activity if isinstance(activity, dict) else None

    def _is_stale(self, stale_after):
        """超过 stale 秒无内容事件。父进程异常退出留下的截断转录没有回合结束
        标记，靠它把残留的运行中子代理在输出层降级。

        外部 CLI 进程仍存活时，长工具执行/长思考不算停滞；曾确认存活、
        之后进程消失且没有结束标记时，则提前在 LIVENESS_EXIT_GRACE 秒后收尾，
        不必等满 --stale。"""
        if not self.last_event_ts:
            return False
        quiet = util.now_ts() - self.last_event_ts
        working = self.state == "working" or bool(self.active_agents)
        if working and self.seen_live:
            if self.cli_live:
                # 只有确实还有未完成的工具/子代理才豁免 --stale；
                # 进程活着但状态卡在 working 时仍按原阈值收尾，避免永久工作中
                if self.pending_tools or self.active_agents:
                    return False
                return quiet > stale_after
            return quiet > min(stale_after, config.LIVENESS_EXIT_GRACE)
        return quiet > stale_after

    def summary(self, stale_after, project=None):
        state = self.state
        stale = self._is_stale(stale_after)
        if stale:
            state = "stale"
        elif self.active_agents:
            state = "working"
        done = sum(1 for t in self.tasks.values() if t["status"] == "completed")
        with self.usage_lock:
            # 子代理用量 = 主转录里的内联 sidechain 行 + 全部独立子代理转录；
            # 增量解析与后台首读都在这把锁内写入，不会读到封口一半的状态
            subagent_tokens = dict(self.subagent_tokens)
            for agent in self.agent_usage.values():
                total = agent.total()
                for i, name in enumerate(usage.CHANNELS):
                    subagent_tokens[name] += total[i]
        return {
            "id": self.id,
            "cwd": self.cwd or self.path.parent.name,
            "project": project or project_root(self.cwd) or self.path.parent.name,
            "title": self.title,
            "model": self.model,
            "version": self.version,
            "git_branch": self.git_branch,
            "state": state,
            "first_event_at": self.first_ts,
            "last_event_at": self.last_event_ts,
            "last_input_at": self.last_input_ts,
            "last_turn_end_at": self.last_reply_ts or max(self.last_turn_end_ts or 0,
                                                         self.last_end_turn_ts or 0) or None,
            "backfilling": self.backfilling,
            "context_tokens": self.context_tokens,
            "compacted_at": self.compacted_at,
            "last_api_error": self.last_api_error,
            "activity": self.activity,
            "cli_live": self.cli_live,
            "is_subagent": self.is_subagent,
            "parent_id": self.parent_id,
            "agent_name": self.agent_name,
            "last_user_message": self.last_user,
            "first_user_message": self.first_user,
            "last_assistant_message": self.last_assistant,
            "tasks_total": len(self.tasks),
            "tasks_completed": done,
            "subagent_count": len(self.subagents),
            # 会话停滞时同步子代理是截断转录的残留，不计入运行中；
            # 异步子代理无回合寿命，仍可能在后台运行
            "subagents_running": sum(1 for a in self.subagents
                                     if a.get("state") == "running"
                                     and (not stale or a.get("async"))),
            "user_msgs": self.user_msgs,
            "assistant_msgs": self.assistant_msgs,
            "tokens": dict(self.tokens),
            "subagent_tokens": subagent_tokens,
        }

    def detail(self, stale_after, project=None):
        d = self.summary(stale_after, project)
        d["tasks"] = list(self.tasks.values())
        # 会话停滞时同步运行条目输出为 stale（副本，累计状态不动）；
        # 活跃会话一旦恢复，条目自动回到 running
        subs = self.subagents
        if self._is_stale(stale_after):
            subs = [dict(sub, state="stale")
                    if sub.get("state") == "running" and not sub.get("async") else sub
                    for sub in subs]
        # 运行中的子代理排最前，其余按 ts 倒序
        d["subagents"] = sorted(subs,
                                key=lambda sub: (sub.get("state") != "running",
                                                 -sub.get("ts", 0)))
        d["tool_uses"] = dict(self.tool_uses.most_common())
        d["recent_events"] = list(self.recent)
        return d
