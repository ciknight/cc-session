"""路径与可调常量。

测试通过 patch 本模块属性替换配置，因此使用处一律以 config.X 形式访问，
不要用 from config import X 把值绑进各自的模块命名空间。
"""
import os
from pathlib import Path

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
# 包目录的上一级才是项目根（templates/ 与 static/ 所在）
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# 首次打开大转录时只解析尾部窗口，向前翻页时再按块加载
MSG_TAIL_BYTES = 2 * 1024 * 1024
MSG_CHUNK_BYTES = 1 * 1024 * 1024
TOOL_RESULT_PREVIEW_CHARS = 8000  # 长工具结果只缓存预览，全文按需重读转录行

# 扫描缓存：保存每个转录已读到的 offset 和累计状态，重启时只解析新增字节。
# 子代理默认不扫描；开启全量扫描时缓存体积较大，降低落盘频率。
SCAN_CACHE_SAVE_SECONDS = 5
SCAN_CACHE_SAVE_SUBAGENTS_SECONDS = 30
SCAN_TAIL_SAMPLE_BYTES = 4096
# 单次轮询最多解析的行数与读取的字节数：超大转录首次回填时分批进行，
# 未读取的字节留在文件里（不占内存、不写缓存），避免长时间占住轮询线程。
# 字节上限是主要约束；行数上限只防极端小行，正常 4 MiB 内不会先触发行数上限。
SCAN_MAX_LINES_PER_TICK = 100_000
SCAN_MAX_BYTES_PER_TICK = 4 * 1024 * 1024
# 未完行的缓冲超过该大小时跳过本次缓存写入（保留旧条目）：
# 超大 base64 行不应让每个缓存周期都把几十 MB 编码落盘
SCAN_CACHE_BUF_LIMIT = 8 * 1024 * 1024

# 冷回填（扫描缓存缺失或失效、要整份重读的转录）交给子进程并行解析：
# BACKFILL_WORKERS 为子进程数，None 按逻辑处理器数自动（至多 8 个），0 关闭；
# 不足 BACKFILL_MIN_BYTES 的转录仍由轮询线程直接解析（进程往返反而不划算）；
# 进程池闲置 BACKFILL_IDLE_SECONDS 后关闭，子进程崩溃后 BACKFILL_RETRY_SECONDS 内不派发
BACKFILL_WORKERS = None
BACKFILL_MIN_BYTES = 256 * 1024
BACKFILL_IDLE_SECONDS = 30.0
BACKFILL_RETRY_SECONDS = 5.0
# 子代理转录的用量首读只在服务启动后这段时间内交给子进程（缓存缺失时成批要读）；
# 运行期间新出现的子代理转录只有一两份，仍由后台线程读完
BACKFILL_AGENT_WINDOW_SECONDS = 120.0

# 发布安全门槛，不接受环境变量、命令行或网页覆盖。Windows 原子改名仅按目标名称，
# 不能同时持续禁止第三方改名并按预期文件身份提交；后台自动清理继续保持关闭。
SECRET_TRANSCRIPT_WRITES = False
# 网页手动替换开关：仅对用户在报告里逐条确认的命中原位脱敏，与后台自动清理分离。
SECRET_WEB_REPLACE = True
# 网页报告：只读且受预算约束，不另外启动扫描队列。
SECRET_SCAN_ENTRY_LIMIT = 10_000
SECRET_SCAN_HTTP_BODY_LIMIT = 16 * 1024

# token 用量按 message.id 去重：同一 assistant 消息的多个 content block 行各带一份相同 usage
# 用量字段版本：1 是按行累计的旧值，2 已去重但没有桶，3 带按日期与模型的用量桶；
# 旧缓存条目（没有 usage_v 或版本更早）恢复后由后台重算补齐
USAGE_VERSION = 3
USAGE_SEEN_LIMIT = 32                         # 每个会话记住最近多少个 message.id（实测重现间隔最大 10 行）
USAGE_RECOUNT_CHUNK_BYTES = 8 * 1024 * 1024   # 旧缓存重算每读多少字节让出一次 GIL
# 独立子代理转录的用量并入父会话：父会话非 working 时每 30 秒看一次子代理目录
# （working 时每轮都看）；轮询线程每轮从每份子代理转录增量读取的字节上限，
# 以及每个父会话每轮合计的上限（增量解析持着会话锁，不能一轮读太久）
AGENT_USAGE_SCAN_SECONDS = 30.0
AGENT_USAGE_CHUNK_BYTES = 2 * 1024 * 1024
AGENT_USAGE_TICK_BYTES = 4 * 1024 * 1024
# 后台重算线程：队列连续为空多少秒后退出（下次登记再起）；旧缓存重算读失败时
# 最多尝试几次、间隔多久（文件已不存在则不重试）
USAGE_RECOUNT_IDLE_SECONDS = 10.0
USAGE_RECOUNT_ATTEMPTS = 3
USAGE_RECOUNT_RETRY_SECONDS = 1.0

# 外部 CLI 存活探测：读 ~/.claude/sessions/<pid>.json（sessionId/pid），
# 校验进程仍存活。用于长工具执行时不被 --stale 误判，以及进程退出后的收尾。
LIVENESS_SCAN_SECONDS = 5
# 曾确认存活的进程消失后，working 会话在多少秒无转录事件后判定为 stale
LIVENESS_EXIT_GRACE = 30
# 回合登记清理的宽限：刚登记的记录这期间不清理（新会话的转录可能还没被扫到）
TURN_LEDGER_GRACE_SECONDS = 120

# cc-switch 管理接口请求体上限：profile/base 内容是 JSON 文本，256 KiB 足够，
# 超限按 _read_body 行为拒绝，避免把大段配置读进内存
CC_SWITCH_BODY_LIMIT = 256 * 1024

# 网页图片消息：base64 在 JSON 中传输，单张/总量同时设限，避免请求与进程内存膨胀
IMAGE_MEDIA_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
IMAGE_MAX_COUNT = 8
IMAGE_MAX_BYTES = 5 * 1024 * 1024 * 3 // 4  # base64 后不超过 API 的 5 MiB 上限
IMAGE_TOTAL_BYTES = 20 * 1024 * 1024
HTTP_IMAGE_BODY_LIMIT = 28 * 1024 * 1024

# 非托管会话的一次性消息排队上限；超出后返回 429
REMOTE_QUEUE_LIMIT = 32
# 保留最近退出的托管进程用于诊断；活动进程不受此限制
EXITED_HOST_LIMIT = 32
# 文件持续消失且项目目录仍可访问，才从在线列表移除并归档
TRANSCRIPT_MISSING_GRACE = 30

# 文件在线预览：文本截断到该字符数（内容模式只读头部字节），图片超限拒绝
PREVIEW_TEXT_CHARS = 2_000_000
PREVIEW_IMAGE_LIMIT = 32 * 1024 * 1024

# 对话解析缓存最多保留的转录文件数（LRU）；同时限制估算 payload 总字节，
# 图片 base64 较大时优先淘汰最久未用且无活动请求的缓存
MSG_CACHE_SESSION_LIMIT = 8
MSG_CACHE_MAX_BYTES = 64 * 1024 * 1024

# webhook 单 worker 的有界队列容量；满时丢弃新事件并限频记录
WEBHOOK_QUEUE_LIMIT = 1000

# 临时探针：打印托管进程 stdout 的后台任务帧，确认 CLI 是否发送 task_updated 等事件
DEBUG_TASK_FRAMES = os.environ.get("CLAUDE_SESSIONS_DEBUG_TASK_FRAMES") == "1"

# 托管命令的实时输出：命令行把输出写进 <TOOL_TASKS_ROOT>/<项目哈希>/<会话 id>/tasks/<task_id>.output。
# None 表示命令行的默认位置 <CLAUDE_CODE_TMPDIR 或系统临时目录>/claude
TOOL_TASKS_ROOT = None

# 提示词模板：服务端全局共享，数量与单条长度设限，避免文件与浮层无限膨胀
PROMPT_TEMPLATE_LIMIT = 100
PROMPT_TEMPLATE_TITLE_CHARS = 80
PROMPT_TEMPLATE_TEXT_CHARS = 20_000
