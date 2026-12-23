# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目简介

监控 Claude Code 会话任务内容和状态的 Web 服务：轮询 `~/.claude/projects/<项目>/<sessionId>.jsonl`
转录文件，实时解析会话状态，提供 JSON API、SSE 事件流和网页看板。代码与文档均使用中文。

## 常用命令

```bash
uv run monitor.py                    # 启动服务（默认 http://0.0.0.0:8765）
uv run monitor.py --port 9000 --stale 600
uv run monitor.py --webhook http://localhost:3000/hook

# cc-switch 命令模式（与 `uv run monitor.py cc-switch ...` 等价，直接复用 cc_switch.py）
uv run cc-switch list
uv run cc-switch status
uv run cc-switch use [--apply-template] <profile> [--local]
uv run cc-switch local [--apply-template] <profile>
uv run cc-switch env [--print] <profile> [args...]   # 临时 settings 启动终端 claude
uv run cc-switch init | sync | add <name> | edit [profile|--base|--private] | remove <profile>
```

打开看板，选择项目后点工具栏「密钥检查」即可只读检查该项目已登记的主会话（含归档、归并的子目录
和 worktree）以及其子代理。报告列出会话、物理 JSONL 行号、类型、总次数和可改写数，可展开命中详情：
固定位置标签、命中长度、是否可改写以及打码后的上下文片段（窗口内命中替换为
`<redacted-token>` / `<redacted-private-key>` 并再过 `mask_text` 兜底），不附原值；每条发现带
`version` 令牌，绑定会话、文件身份/大小/mtime、行号和规则。身份唯一时可以打开对应会话的只读视图：
会逐行核验当前转录归属，不与普通会话共用消息缓存，不能安全复核或转录超过 32 MiB 时不打开。
检查至多使用 20 秒软预算、128 MiB 读取量、100,000 行读取、10,000 个登记或目录条目及 200 条报告；
超限、文件变化或归属不明时标明部分完成。只用内置检测规则，不读取用户凭据配置。
轮询读到新完整记录并命中时，侧栏项目显示「发现疑似密钥」（内存标记，服务重启清空）。看板展示
默认打码：会话列表/详情、消息与工具结果、实时流式文本/思考/工具参数、命令实时输出、审批预览、
提问选项、作业摘要与错误都在服务端发出前替换为 `<redacted-token>` / `<redacted-private-key>`
（预览无法安全生成时只允许拒绝/跳过）；原始转录、实际发送给模型的内容和审批回写的
`updatedInput` 保持原样，webhook 事件也不做全面打码。图片、附件和任意项目文件不做 OCR 或解码
搜索；通用文件预览拒绝直接读取 `CLAUDE_DIR` 内部记录、命令输出根与标准 `~/.cc-switch` 配置，
这不是对宿主机文件接口的访问控制，也不保证找出已复制到工作目录的副本。
**后台自动清理仍关闭**（`SECRET_TRANSCRIPT_WRITES = False`），等网页手动替换实测稳定后再开；
网页手动替换由 `SECRET_WEB_REPLACE = True` 单独控制：报告里身份唯一且可改写的发现可点「替换」，
二次确认后 `POST /projects/secret-replace` 在项目归属、唯一身份、版本令牌、活跃写入者（托管/一次性
任务/排队/working/回填/登记 CLI 进程，子代理查父会话和父 SID）和每文件扫描锁下，复用
`rewrite_file` 的 `line_rules` 模式与 Windows NTFS 写入保护，只改所选行中该规则的命中，成功后强制
重扫该转录。Windows 上仍无法把目标身份核对与改名替换合成一个原子操作，替换是限定条件下的尽力
保护；不提供命令、全量或按会话整体替换；已发出的副本（浏览器、通知、日志、备份）无法追回，
实际泄露的凭据需在签发处撤销或轮换。

- 依赖管理用 [uv](https://docs.astral.sh/uv/)：`uv add <pkg>` 添加依赖，改完 `pyproject.toml` 后 `uv lock`。
- 无测试框架、无 lint 配置；直接依赖 Jinja2 与 psutil（系统面板采样），其余为标准库。
- 单元测试：`PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`；
  前端测试：`node --test tests/test_frontend_controls.js`。
- 真实 CLI 权限冒烟（会调用模型）：`CLAUDE_SESSIONS_SMOKE=1 uv run python tests/smoke_permission_live.py`；
  AskUserQuestion 冒烟加 `SMOKE_ASK=1`。
- 可用 `CLAUDE_CONFIG_DIR` 环境变量指向其他 Claude 配置目录做测试。

## 架构

根 `monitor.py` 是入口与兼容 facade（re-export 公共符号，`import monitor` 的旧用法与
`uv run monitor.py` 均不变）；实现按职责拆在 `claude_sessions/` 包：

- `core.py` — `Monitor`：会话注册表、轮询扫描、远程消息/队列、审批协调、事件分发（协调中枢）、
  用量汇总入口（`usage_report`）
- `usage_history.py` — 已清理转录的用量历史与三张汇总表（按 SID 去重与在线对账），锁序 `history_lock → mon.lock`
- `hosted.py` — `Hosted`：常驻 claude 进程（stream-json 双向）
- `session.py` — `Session`：单个转录的累计状态与列表/详情投影
- `transcript.py` — 转录行解析（`parse_msg_line` 等对话消息提取）
- `secret_rules.py` — 内置检测规则（PEM/OpenSSH 私钥与已知 token 格式），离线检查与展示共用；
  `secret_display.py` — 展示打码（`mask_text` / `mask_clip` / 流式 `StreamMask`，失败关闭）；
  `secret_browser.py` — 浏览器事件投影（`browser_event`：打码展示字段、去机器用 `tool_input`）；
  `secret_report.py` — 项目级只读检查；`http_api.py` — `make_handler`：REST/SSE/hook 回调/静态资源
- `interactions.py` — `Interaction` 与审批预览；`system.py` — 系统采样、电源与推迟睡眠；
  `orphans.py` — 托管残留进程观察；`commands.py` — slash 命令扫描；
  `turn_ledger.py` — 正在执行的托管回合登记表（原子写、宽松加载）；
  `tool_tasks.py` — 托管命令的实时输出：跟着命令行写的任务输出文件读末尾；
  `prompts.py` — 常用提示词模板的服务端 JSON 存储（原子写、mtime 自动重载、数量/长度/字符校验）；
  `fileview.py` — 文件预览的分类、文本解码（BOM/UTF-16 启发 → utf-8 → gb18030 回退）与单段 Range 解析；
  `cc_launch.py` — cc-switch profile 启动辅助（临时 `--settings` 文件、用户 settings/hook 合并、解析优先级）；
  `cc_switch_cli.py` — `cc-switch` 命令模式（复用 `cc_switch.CCSwitch` / `cc_launch` / `util`，
  切换后通知看板标记托管失效）；`util.py` — 纯工具函数；`config.py` — 路径与可调常量；
  `hook.py` — hook 客户端；`app.py` — CLI 入口与完整用法文档

**可替换依赖约定**：`config` 常量、`system` 电源/采样函数、`util.now_ts` 时钟一律以
模块属性访问（`config.X` / `system.X` / `util.now_ts()`），测试 patch 对应模块属性即全局生效；
其余纯函数自由 from import。根级另有扫描缓存 `scan_cache.py` + 冷回填的子进程池 `claude_sessions/backfill.py` + 会话偏好
`session_preferences.py` + cc-switch 完整 Python 实现 `cc_switch.py`（含 `cc_switch_templates/` 内置 profile/base 模板；
原独立 cc-switch 仓库已归档并已移除本地副本，遗留设计文档与旧 README 收录在 `docs/cc-switch/`）+ Jinja 模板 `templates/index.html` +
独立文件预览页 `templates/preview.html` +
本地前端依赖 `static/marked.min.js`、`static/purify.min.js`（不依赖外网 CDN）。

### 数据流

1. **轮询线程**（`Monitor.run` → `scan_once`）：按 `--interval` 秒扫描 `CLAUDE_DIR/projects/*/*.jsonl`，
   每个 `Session` 维护文件 offset 增量读取，半行留在 buffer 下次拼接。同一路径由
   每文件扫描锁串行化，stat/读文件/缓存校验**和逐行解析**都在 `mon.lock` 外执行，
   只有注册、截断判定、offset/buffer 提交持全局锁，慢盘或大增量不阻塞 HTTP 与审批。
   单次轮询最多解析 `config.SCAN_MAX_LINES_PER_TICK` 行、读取
   `config.SCAN_MAX_BYTES_PER_TICK` 字节，超大转录首次回填时分批进行；未读取的字节
   留在文件里，未解析的整行留在 `Session.buf`（offset 仍是已读位置），文件没有新增时
   也继续消化。缓冲积压达到字节上限时先暂停读取、把缓冲解析完，避免“读得快、解析得慢”
   导致 buf 无限增长。未完成行缓冲超过 `config.SCAN_CACHE_BUF_LIMIT` 时跳过本次缓存
   写入并保留旧条目，避免大 base64 行反复编码落盘。单行解析异常只记录并跳过，
   不能让整批从同一位置反复回放。每 `config.LIVENESS_SCAN_SECONDS` 秒读取
   `CLAUDE_DIR/sessions/<pid>.json`，用 PID 存活校验外部 CLI 是否仍在运行（见「状态机」）。
   运行期间可经 `POST /sessions/reload` 安排一次对账：扫描线程在下一轮 `scan_once` 开头
   只登记/stat 全部路径（不解析正文），强制移除转录已不在原路径的会话（忽略 30 秒宽限与
   项目目录存在性，保留 `cli_live`、托管存活、`busy`、`starting_sids`、正在脱敏和正在解析的
   会话），清理其扫描/消息缓存并广播 transient `sessions_reloaded`；正文仍按上述额度回填。
   登记时从文件头补出 `cwd`，避免列表短暂按存储目录名归组。创建时间早于服务启动的文件、
   以及重载登记的新/换代会话，首次回填静默历史事件。登记遍历不完整
   （新路径暂时读不到）时本轮保留待清理会话、不归档并标 `partial`；`_retire_missing` 也会
   避开“本轮枚举到但没能登记的同 SID 路径”，避免新路径恢复前把旧用量归档（已登记的同 SID
   路径不算，同一 SID 出现在多个项目目录是既有情况）。
2. **行解析**（`handle_line`）：逐行 JSON 解析，更新 `Session` 的 cwd/git 分支/模型/token 用量
   （含按"本地日期|模型"累计的用量桶）/工具统计/任务清单/状态等。事件经 `emit` 分发给 SSE 订阅者和可选 webhook
   （webhook 走单 worker 有界队列，容量 1000，满时丢弃新事件并限频记日志）；
   **启动历史只回放不推送**（按文件初始长度界定，预算导致跨轮回填时也静音；`backfilling` 期间不判中断、不续跑）。
   Agent/Task 工具调用的子代理条目带 tid/state（running/done/error），tool_result 回传时翻转
   状态并发 `subagent_done`；**后台异步 Agent 例外**：`toolUseResult.isAsync` 的回传只是
   "已启动"确认，条目保持 running（标记 async、不解除 working），完成以后续
   `<task-notification>`（user 消息或新版 `queue-operation` 行的 `content` 字符串）
   按 `<tool-use-id>` 配对收尾，`turn_duration` 清扫跳过
   async 条目。父进程异常退出会留下截断转录（无 tool_result/turn_duration），
   `summary()`/`detail()` 在会话 stale 时把非 async 的运行条目输出为 `stale`
   （仅输出层副本，累计状态不动，前端渲染空心灰点）；async 条目无回合寿命，不降级。
   `parse_msg_line` 把 `<command-name>`/`<local-command-stdout>`
   系统行解析为 command/command_output part。
3. **HTTP 层**（`make_handler`，`ThreadingHTTPServer` + `BaseHTTPRequestHandler`）：
   `GET /` 渲染看板模板，`/sessions`、`/sessions/<id>`、`/sessions/<id>/messages` 返回 JSON，
   `/events` 是 SSE 流（连接先发 `snapshot`，随后推增量），`/static/` 提供静态文件。
   `GET /file?path=…&download=1` 下载原始字节（不受预览截断限制）。
   `GET /view?path=<绝对路径>` 渲染独立预览页（`preview.html`：md 渲染/文本/图片/
   音视频内联播放，页内相对链接按被预览文件所在目录继续跳 `/view`）；`GET /file?path=` 按类型返回
   文件内容，`&meta=1` 只回元信息（`fileview.classify_file` 五类，音视频为 `media`、附 `mime`；文本截断
   `config.PREVIEW_TEXT_CHARS`、只读头部字节，图片限 `config.PREVIEW_IMAGE_LIMIT`，
   svg 按文本防同源脚本，二进制与音视频流式下发带附件头（「下载」入口）；query 里的 `+` 先还原成
   `%2B` 再 parse_qs，文件名里的真实 `+` 不被吞成空格）。
   HTML 文件的预览页“渲染预览”入口改走 `GET /fs/<绝对路径>`：文档 URL 保留目录层级，
   按扩展名返回真实 Content-Type（`fileview.render_content_type`：html/css/js/json/
   图片/字体/wasm/音视频），页面里的相对 css/js/图片因此按同目录继续走 `/fs`；文本统一
   转码为 utf-8，图片/字体/SVG/二进制原样流式（不能走 decode_text，否则字体字节被改写）。
   默认带 `Content-Security-Policy: sandbox`（脚本可跑但读不到同源 API/存储），
   `?trusted=1` 由预览页“完整渲染”入口使用并经 confirm 确认风险：去掉沙箱后
   ES module/fetch/字体/localStorage 按同源工作，页面脚本也能调用本服务接口。
   渲染响应带 `Cache-Control: no-store`；文本超过 `TEXT_HEAD_BYTES` 返回 413
   （渲染模式不静默截断，否则只加载半截 HTML/CSS/JS）。`/file` 的内容响应同样 no-store。
   流式应答支持单段 `Range`（`fileview.parse_range`：命中回 206 + `Content-Range`，越界回
   416，多段/非法/重复头行忽略给整文件，一律带 `Accept-Ranges: bytes`；`Content-Range` 的
   起止与请求一致、只在越界时截短——Safari 的请求总带结束位置，对不上就拒绝播放）。
   预览页的音视频用原生 `<video>`/`<audio>`（`controls`、`preload="metadata"`、视频
   `playsinline`），`src` 走 `/fs`：拖进度条与 iPhone Safari 的 `Range` 探测都靠它。能否
   解码由浏览器决定（Safari 不解 Ogg、Firefox 不解 QuickTime），元素 `error` 时回退为
   提示 + 下载；0 字节文件（尚未写入完成）不建播放器，直接提示文件为空。浏览器 seek
   会掐掉旧请求，响应头或正文写入遇 `OSError` 静默返回。
   `/sessions/<id>/messages` 支持 `limit`（默认 100）、`before`、`from` 分页。
   会话列表/详情额外投影 `activity`（当前步骤）、`active_model`（当前模型）、
   `cli_live`（外部 CLI 进程仍存活）、`selected_profile`/`effective_profile`/
   `effective_profile_missing`/`project_profile`/`project_model`（详情另有 `profile_default_model`/
   `profile_effort`），详情合并托管重试后的 `last_api_error`。
   托管进程通过 `POST /hook/PreToolUse` 接收 AskUserQuestion（仅回环 + 令牌）。
   `POST /sessions/<id>/approval` 设置审批模式，`POST /sessions/<id>/effort`
   设置托管思考档位（low/medium/high/xhigh/max/default），
   `POST /sessions/<id>/fast` 切换托管会话的 fast mode（body `{"fast": bool}`，
   仅托管支持，会话级不持久化）。`POST /sessions/<id>/resume` 重新托管没跑完的托管回合并发
   续跑提示（同会话 5 分钟内最多 3 次；404 会话不存在、409 没有被打断的回合或还有进程开着它、
   400 目录不可用），`POST /sessions/<id>/dismiss-interrupted` 忽略它；两者与其他执行类写接口
   一样要求 JSON 内容类型。`POST /sessions/reload` 异步安排重载：`projects` 根不是目录或
   扫描线程未运行时返回 503，重复请求合并返回 202 `{"queued": true, "pending": bool}`；
   完成后通过 SSE transient `sessions_reloaded`（`{added, removed, kept, partial, total}`）
   通知，前端 header「↻ 重载」按钮据此刷新列表。
   `GET /projects/starred` 读取项目星标（含 `revision`），`POST /projects/starred`（body
   `{"cwd": 项目路径, "starred": bool}`）切换星标并广播 `projects_starred_changed`（transient，
   带全量列表与 `revision`），全局 SSE 快照带 `starred_projects` + `starred_revision`；
   存 `CLAUDE_DIR/claude-sessions/project-stars.json`。
   `GET/POST /prompt-templates` 与 `DELETE /prompt-templates/<id>` 管理常用提示词模板，
   存 `CLAUDE_DIR/claude-sessions/prompt-templates.json`；每次操作前比对文件 mtime/size，
   运行期间手改文件会自动重载，损坏文件修复后也能自动恢复。网页发送框「模板」浮层支持搜索、
   插入光标处、保存当前输入、编辑与删除。
   cc-switch 完整并入（详见「关键设计决策」）：`GET /cc-switch?cwd=`（无 cwd 只给全局状态；
   带 cwd 校验已知项目并附 local 目标与 `project_*` 字段）、`GET /cc-switch/profile?name=`、
   `GET /cc-switch/profile/edit?name=`、`GET/POST /cc-switch/base`、`POST /cc-switch/init`、
   `POST /cc-switch/sync`、`POST /cc-switch/profiles`、`POST /cc-switch/profiles/update`、
   `DELETE /cc-switch/profiles/<name>`、`POST /cc-switch/global`、`POST /cc-switch/local`、
   `POST /cc-switch/project`（项目默认 profile+模型）、`POST /cc-switch/invalidate`（仅回环：
   命令模式直接改配置后通知看板标记受影响存活托管 `needs_rehost`，scope 为 `global`/`local`/`profiles`）、
   `POST /sessions/<id>/profile`（会话覆盖，
   可带 `model`）；`/new`、`/hosted` 接受可选 `profile`。管理页路由 `GET /profiles` 与
   `/usage` 一样回 SPA 模板。所有写接口沿用 JSON Content-Type / 同源校验与固定错误文案。
   `GET /system` 返回宿主机 CPU/内存快照（psutil），`POST /system/power` 执行重启/关机/睡眠（Popen 不等待、Windows 重启/关机带 /t 3 缓冲），
`POST /system/sleep-timer` 定时睡眠（服务端 `threading.Timer` 内存态，minutes 0-720、0 取消，
`GET /system` 的 `sleep_timer_remaining` 随轮询返回剩余秒）。
`POST /system/keep-awake` 开关「干活时推迟睡眠」（仅 Windows `SetThreadExecutionState(ES_SYSTEM_REQUIRED)`：
只挡 idle 自动睡眠，不唤醒已睡系统、不妨碍屏幕关闭与定时/手动睡眠；有非 stale 的 working 会话时持有，
只由同一轮询线程设置、解除，15 秒评估一次，开关变动时唤醒评估，线程退出自动失效；开关持久化在 `claude-sessions/power.json`）。
`OrphanWatcher`（`orphans.py`）每 60 秒采样托管进程后代树（退出时 ppid 可能断链，故持续采样），
托管退出后仍存活的后代列为残留进程（PID 复用一律比对 create_time，只读短进程名），
`GET /system` 带 `orphans` 列表，`POST /system/orphans/end` 按 pid 或 all 发送 terminate。
4. **远程发消息/托管**（`send_message` + `Hosted`）：`POST /sessions/<id>/message` 用
   `claude -p --resume` 跑一轮（异步 job，`GET /jobs/<id>` 查询）；`POST /hosted` 启动
   stream-json 双向的常驻 claude 进程，消息立即写 stdin（忙时由 CLI 排队并在工具轮之间
   吸收），已托管会话的 message 请求自动路由到常驻进程。托管进程带 `--permission-prompt-tool stdio`，
   权限请求经 `/interactions` 审批；`POST /sessions/<id>/interrupt` 中断当前回合。
   stdout 的 `rate_limit_event` 存入 Hosted，投影为 `/hosted/list`、`/sessions`、detail 的
   `hosted_rate_limit`（`util.active_rate_limit` 过滤已过 `resets_at` 的记录）；
   `conversation_reset`（如 `/clear`）先记录并广播，随后按下一帧真实 `session_id`
   迁移 `Hosted.session_id`、`hosted_by_sid`、交互和 job，并发 `hosted_session_switched`。
   `system/task_progress|background_tasks_changed` 探针仅在
   `CLAUDE_SESSIONS_DEBUG_TASK_FRAMES=1` 时打印（`task_started` / `task_updated` /
   `task_notification` 已接入实时输出，不再打探针）。
   接口无鉴权，不要暴露到不可信网络。

### 关键设计决策

- **会话以文件路径为键**（`Monitor.sessions`）：同一 session id 可能出现在多个项目目录
  （恢复/移动过），按 id 键控会让两个文件的读取 offset 互相干扰。对外接口用
  `by_sid`/`unique_sessions` 按 id 去重（取最近活跃的）。
- **任务清单双来源**：从转录里的 `TaskCreate`/`TaskUpdate` 工具调用推断，但
  `~/.claude/tasks/<sid>/*.json` 目录存在时以它为准（`_merge_task_dirs`）。
- **对话消息按需增量提取**（`parse_msg_line`）：不随轮询解析，只在请求
  `/sessions/<id>/messages` 时解析；`Monitor.msg_cache` 以转录文件路径为键（同 SID
  多文件互不干扰），记录每个文件的读取 offset、已解析消息和 tool_use 索引，
  后续请求只解析新增部分（offset 按实际读取字节推进，stat 与 read 之间追加不重复解析）。
  超过 2 MiB 的转录首次只解析尾部窗口，`before` 翻页时按 1 MiB 块向前加载并前插，
  旧窗口里因 tool_use 在窗口外而独立展示的结果/备注此时并入对应工具条目；
  缓存最多保留 8 个最近使用的文件（LRU，活动请求不淘汰，超限允许暂时），并限制
  估算 payload 总量 64 MiB；文件数或字节超限时都淘汰最久未用缓存。每个文件有独立解析锁。
  跳过 sidechain（子代理对话）。用户和助手正文、思考与压缩摘要保留全文。工具结果文本超过
  `config.TOOL_RESULT_PREVIEW_CHARS`（8000 字符）时只缓存预览，附 `truncated` 和 `full_ref`；
  「查看全文」在新标签页打开 `GET /sessions/<id>/tool-result?ref=<full_ref>`（纯文本），
  按字节偏移只重读对应行，核对行哈希后按合并前的 part 下标取结果，转录改写时返回 409。
  工具结果合并行级 `toolUseResult`（diff/stdout/图片），
  用户与工具结果中的 base64 `image` block 保留为图片 part，并附 SHA-256 `image_id`
  供前端做轻量 DOM 签名；`toolUseResult.file.base64` 只是同图元数据，不重复渲染。
  `isMeta` 分 boilerplate / sourceToolUseID / origin 注入三种语义。
  回合执行中追发的消息没有 user 行：命令行只在消息被模型接收的位置写一行
  `attachment{type:queued_command, commandMode:prompt}`，按该位置解析成用户消息
  （后台任务通知、`<agent-message>` 等代理间消息的同类附件不算；附件带 `origin.kind`
  且不是 `human` 的也不算）。
  工具 part 额外带 `input_data`（白名单字段：command/file_path/pattern/prompt 等）与
  `summary`，diff 结果带 `stats`（增删行数），异步 Agent 回执提取 `agent_id`；
  `system/compact_boundary`、`isCompactSummary`、`thinking` block 分别解析为
  compact / compact_summary / thinking part，前端折叠展示。
- **子代理会话**：`projects/<proj>/<parent>/subagents/agent-*.jsonl` 默认**不扫描**（懒加载），
  id 为 `<parent>::agent-<hash>`，默认不在 `/sessions` 返回；`?include_subagents=1`
  或请求子代理 id 时才解析，`--scan-subagents` 可在启动时全量扫描。只读、不能发消息或托管，
  网页进入子代理视图时用只读提示替代发送框并提供「返回父会话」。
  会话 ID 在 URL 里经过 `encodeURIComponent`（`::` 变 `%3A%3A`），HTTP 层按路径段解码后再查。
  子代理转录的每一行都带 `isSidechain`；解析主转录时跳过这类旁支行，但查看子代理自身文件时
  必须 `include_sidechain=True` 当主对话解析，否则对话为空。
  父会话的 `subagent_count` 来自主转录的 Agent/Task 工具调用，不依赖子代理转录。
  子代理条目记录 `tid/state/async/type/description/prompt/model/agent_id`；前端把 Agent/Task
  工具调用渲染成子代理卡片，并在对话上方用后台任务条列出运行中的条目
  （所有宽度下只占一行：第一个 chip + `+N` 计数；点计数展开全部 chip，条首 ⌃ 收回，
  展开时限高 `min(30vh,240px)` 内部滚动，避免任务条吃掉大半屏）。
- **扫描缓存**：`scan_cache.py` 把每个转录的 offset、末尾 4 KiB 校验值和累计 Session 状态存到
  `CLAUDE_DIR/claude-sessions/scan-cache.json`；重启时校验一致就只读追加字节，截断/重写/缓存损坏
  时回退全量解析。默认只缓存主会话，开启 `--scan-subagents` 时降低落盘频率。
- **冷回填并行化**（`backfill.py`）：缓存缺失或失效、要整份重读的主转录（不足
  `config.BACKFILL_MIN_BYTES` 的除外）在登记后交给子进程池解析，而不是由轮询线程每轮读
  4 MiB：子进程跑的是同一套逐行解析（`Monitor._parse_lines` → `handle_line`），交回的
  `{offset, buf, tail, state}` 与缓存条目同形，主进程核对文件身份后按“缓存命中”登记。
  只派发**静音的历史**——整份文件都在 `replay_until` 与 `secret_replay_until` 之内（文件早于
  服务启动），并按登记时的长度解析，之后追加的字节仍由轮询线程按实时规则处理（事件、密钥
  检测都不漏）。派发期间 `Session.remote_pending` 为真（仅内存态），轮询线程跳过该文件、
  不判中断；落盘的是解析前的空状态。交回时文件已被替换/截短/不在则撤销登记、下一轮重新
  登记；子进程失败则 `remote_tried` 让该会话退回逐轮解析，不重复派发。子进程数为
  `config.BACKFILL_WORKERS`（None 按逻辑处理器数自动，至多 8 个；0 关闭），进程池按需启动、
  闲置 `BACKFILL_IDLE_SECONDS` 后关闭，子进程崩溃后 `BACKFILL_RETRY_SECONDS` 内不派发，
  优先级低于正常（不与用户手头的工作争抢）；服务关闭时直接结束正在解析的子进程。
  子代理转录的用量首读在轮询线程开始运行后的 `BACKFILL_AGENT_WINDOW_SECONDS` 内也走进程池
  （`_agent_pool_active`；缓存缺失时成批要读），其余时候仍由后台线程读完；
  `usage_recount_inline` 同步模式下从不派发。一批交回后打印 `[backfill] 并行回填 N 份转录，用时 X 秒`。
- **worktree 归并**（`project_root`）：`<proj>/.claude/worktrees/<name>` 视为属于 `<proj>`，
  看板按项目分组依赖此逻辑。
- **已迁移项目目录**：转录里的历史行仍带搬迁前的 cwd；同一 Claude 项目存储目录下若已有
  会话的 cwd 与该目录名（`util.claude_project_slug`）对应且路径存在，而旧 cwd 已不存在，
  扫描时把旧会话 cwd 对齐到新路径（候选不唯一、旧路径仍存在或存储目录不匹配时保持原样）。
- **会话 cwd 漂移**：Claude Code 的 Bash/PowerShell 工具会把项目内 `cd` 后的子目录写进
  转录 `cwd`。`handle_line` 忽略落在当前 `sess.cwd` 之内的新 cwd（进入 worktree 除外）；
  `_repair_drifted_cwd`（`_apply_cwd_migrations` 开头）对已漂移会话按转录所属
  `projects/<目录名>` 从当前 cwd 向上找 slug 相同的已存在祖先目录并锚回项目根（worktree
  路径不锚定，Windows 上 slug 比较大小写不敏感），保证会话页 `/cc-switch` 与消息、托管、
  续跑（含旧回合记录里的漂移 cwd）都用项目目录启动 CLI。
- **状态机**：`working`（有活动且助手未完成回复）/ `idle`（`system/turn_duration`；
  当前为托管/SDK、子代理自身或从未见过该标记时也认 `stop_reason=end_turn`；主链上助手以 `end_turn` 正常收尾且
  没有待回传工具时记 `last_end_turn_ts`——随缓存落盘，托管/SDK 模式的 CLI 不写 `turn_duration`，
  `last_reply_ts` 统一成功水位投影为 `last_turn_end_at`，同轮两种结束信号不重复推进；turn_duration 清扫时
  `active_agents` 收敛到仍运行的异步 Agent）/ `stale`（超过 `--stale`
  秒无内容事件，在 `summary()` 输出时动态计算）。
  重试耗尽的 `assistant/isApiErrorMessage` 是**回合终态**（CLI 不再写
  `turn_duration`）：记录错误、清 pending、按 `_end_turn` 收尾，否则会话会永久停在
  working。该消息的 `message.model` 是 `<synthetic>`，不能覆盖真实模型。错误终态
  **不推进 `last_turn_end_ts`**，前端不把它算作“新回复”/未读，通知按失败类展示
  `turn_finished.error`。主转录中的 sidechain 错误属于子代理，不影响主会话；子代理
  自身转录则直接收尾为 idle。
- **活动心跳**（`Session.activity`）：每行转录同时记录当前步骤
  `{kind, label, since, tool/attempt/max_retries}`——用户输入/tool_result 后是
  「等待模型响应」，tool_use 是「执行 <工具>」，assistant 文本是「模型输出中」，
  api_error 是「模型服务重试中」，回合结束清空。网页把它显示在发送区上方的浮动胶囊里，
  本地每秒刷新已持续时长，长工具/长等待时不会只剩一个静止的「助手」。
- **存活探测**（`liveness.read_cli_sessions`）：外部 CLI 在
  `~/.claude/sessions/<pid>.json` 登记 sessionId/pid；每次都校验 PID 仍存活
  （Windows 用 OpenProcess，不能用会杀进程的 `os.kill(pid, 0)`），并在 Windows 上
  用 `procStart` 与进程创建时间比对排除 PID 复用。Monitor 自己发起的非托管一次性
  任务（`self.busy`）不在注册表里，也计入存活集合。进程存活时，只有仍有
  `pending_tools`/`active_agents` 的 working 会话才豁免 `--stale`（长 Bash/长思考
  不被误判）；曾确认存活过（`seen_live`）之后进程消失，则 `LIVENESS_EXIT_GRACE`
  秒无事件即按中断收尾，不必等满 `--stale`。`seen_live` 不跨服务重启恢复，
  避免误伤不写注册表的旧版 CLI。
- **API 错误识别**：`util.api_error_fields` 统一解析 `system/api_error`、
  `system/api_retry` 与合成 assistant 错误消息；文本优先取 `error.formatted`
  （如 DNS/网关提示），而不是只有 "Connection error." 的 `error.message`，并归类为
  `network` / `rate_limit` / `server` / `auth` / `other`，保留 status/code/重试次数/
  退避毫秒。前端横幅按类型给标题（「无法连接模型服务」等）、重试次数与倒计时，
  SSE `api_error` 到达即更新；正常 assistant 输出清除，错误终态保留。
  托管进程 stdout 的 `api_retry` 通过 `merge_hosted_retry` 合并进会话详情：
  取转录记录与 stdout 中较新的一条，回合结束（`last_turn_end_at >= retry.ts`）后
  只留作诊断，不再显示“正在重试”。
- **模型投影**：`Session.model` 表示最近一条真实回复的模型（跳过 `<synthetic>`）；
  列表/详情的 `active_model` 表示当前实际生效的模型（托管 `process_model` 优先，
  其次用户保存的选择，最后回退 `model`），网页展示用它，切换模型后立即反映。
- **展示打码**：`secret_display` 在服务端生成展示值——批量文本用 `mask_text`/`mask_clip`
  （先按完整原文识别再裁剪，占位符整个保留），实时流用 `StreamMask`（已知前缀立即出占位并吞掉
  候选主体；私钥从 BEGIN 遮到同标签 END；`feed` 只发确定的“安全前缀”，`finish` 不原样放出未判定
  尾巴，扫描失败或超上限整值换成 `HIDDEN_TEXT`）。接入点都在“真实输出被裁剪/摘要前”：转录解析
  （正文、思考、压缩摘要、工具参数白名单、diff 的 PEM 配对、工具结果与全文）、`handle_line` 的
  标题/首末消息/任务/子代理/API 错误、作业摘要与结果、托管 `stream_text`/思考/工具预览、
  `tool_tasks` 的命令输出（解码与去 ANSI 之后、`TAIL_CHARS` 裁剪之前）、`stderr_tail` 与审批/提问
  预览。`Monitor.emit` 给 SSE 与 `sess.recent` 放 `secret_browser.browser_event` 投影，webhook 仍收
  原始事件；交互卡的浏览器版本去掉 `tool_input`、问题/选项按序号作答（`answers_indexed`），
  服务端从仍待处理的原题还原答案；预览 `unavailable` 时只能拒绝/跳过。`util.api_error_fields`/
  `result_error_text` 提供 `text_transform`，在分类/拼接完成、首次裁剪前接入。扫描缓存恢复时把
  旧条目里的展示字段再洗一遍（旧缓存是打码前写入的）；`message.id`、`tool_use_id`、分页与用量
  统计不受占位符影响。前端用版本对账流式文本/预览/命令输出（`revision`，工具输出另加
  `generation`），较新但更短/为空的帧能覆盖旧显示；本地发送回显不显示、不逐字比对原草稿，
  显示的是 202 回包里服务端打码后的 `text`（`/message`、`/new`、`/hosted` 都带）。
- **双时钟**：`last_input_ts` 只由真实用户输入推进（排除 tool_result、isMeta、
  origin/promptSource 注入、中断标记），`last_event_ts` 是最后一条带时间戳的转录事件；
  列表按 `last_input_ts` 排序、回退 `last_event_ts`。
- **用量按消息去重**：Claude Code 把同一条 assistant 消息按 content block 写成多行、每行带一份
  相同的 `usage`，`handle_line` 按 `message.id` 只计一次（`claude_sessions/usage.py`；同一 id
  数值变大时只补差值，`<synthetic>` 与 `isApiErrorMessage` 不计，没有 id 的行各算一次），每个会话
  只记最近 `config.USAGE_SEEN_LIMIT` 个 id 并随扫描缓存落盘。内联 sidechain 行进 `subagent_tokens`，
  `tokens` 只算主对话（子代理自身转录仍记在 `tokens`）；`assistant_msgs` 同样按消息计。
  当前版本的 CLI 把子代理对话存成独立转录（`<parent>/subagents/agent-*.jsonl`），主转录里没有
  sidechain 行，所以另有**子代理转录并入父会话**：每份转录一个 `usage.AgentUsage`，挂在父会话的
  `agent_usage` 上，对外 `subagent_tokens` = 内联行 + 全部子代理转录。落盘只有
  `[offset, 四通道]`，offset 停在未封口消息的起点、该消息的用量不计入——重启后从 offset 重读即恢复，
  不必保存 message.id。首次遇到的文件登记后台线程从头读完（与旧缓存重算共用线程和队列）；之后
  父转录有新增或父会话 working 时每轮增量跟读，其余每 `config.AGENT_USAGE_SCAN_SECONDS` 看一次
  目录；变短按截断重读，消失则丢弃；增量解析与首读结果都在 `usage_lock` 内写入。读失败的文件
  只登记一次、不重试。
  旧缓存条目没有 `usage_v`：恢复后由后台线程把已解析位置（`offset - len(buf)`）之前的 usage 重算一遍一次性校正
  （跨缓存边界的消息从增量里扣掉、尾部 id 并入 `usage_seen`；登记到应用之间 `usage_seen.hold`
  为真、不淘汰），完成前 `save_scan_cache` 沿用旧条目；读失败且文件还在时重试
  `USAGE_RECOUNT_ATTEMPTS` 次，仍失败或文件已不在才标记版本以免条目被永久冻结；
  测试用 `usage_recount_inline` 同步执行。
- **用量桶与用量面板**：每条可计的 assistant 行按"本地日期|模型"进一个计数桶
  `[input, output, cache_read, cache_creation, messages]`——主转录在 `Session.usage_buckets`，
  子代理转录在 `AgentUsage.buckets`（未封口的那条消息另存 `[桶键, 四通道]`，报表与历史都算上它，
  否则每份转录的最后一条永远进不了面板）。与 `tokens` 同一套去重和重启恢复：各桶四通道之和
  恒等于 `tokens + subagent_tokens`（子代理转录另加未封口的那条），补的差值归第一次登记的桶。
  `USAGE_VERSION = 3`：版本更早的缓存条目走后台重算补出桶——重算结果多一份 `buckets`，
  跨缓存边界的消息按 `usage.carried_buckets` 从轮询线程那一侧的桶里扣掉；旧条目恢复时清空
  `usage_seen`（它记的是区域末尾的消息，留着会被当成跨边界的）。子代理转录只有 6 个数的旧状态
  整份重读一次补桶。`GET /usage/stats[?days=N]` 把所有桶加上历史文件汇总成按天、按模型、
  按项目三张表（`/usage` 是看板页面，接口放在子路径上），`pending` 是还没补齐的会话数。
  首轮扫描结束后，或运行期间文件持续消失 30 秒后，将被清理会话的桶并进 `claude-sessions/usage-history.json`
  （v2 保留每路径贡献，恢复时用在线值替代，再归档时替换贡献；旧 v1 无法精确对账时保留原汇总并提示，历史不可读时拒绝覆盖）
  （按路径去重、原子写入、失败留待下次启动、按在线会话相同的项目归并规则），项目目录整个
  不在的不算清理（盘没挂上时文件还会回来）。归档时从路径还原 SID：同一 SID 已在其它路径
  在线的旧条目跳过，同 SID 的多份死转录只归档 `last_event_ts` 最新一份，历史里同一 SID
  最多一条；重载与每次启动都会用 `reconcile_online` 扣掉旧版本留下的“SID 已在新路径在线”
  条目，避免移动或重启后与在线用量双计。`GET /usage/stats` 的在线表按 SID 去重（取
  `last_event_ts` 最新的一份，与 `unique_sessions` 一致），但会冲抵**所有**在线路径的
  归档贡献，复制目录不再让用量翻倍。历史文件另记 `projects`（并入过的会话的项目根）：
  归并映射用「在线会话 ∪ 本批全部条目 ∪ 历史里记下的项目根」整批只算一次，祖先与子目录里的会话
  一起被清理、或祖先先被清理时仍落在同一行；在线表不变（祖先先被清理时，还在线的子目录会话
  暂时单独成行）。
- **claude 进程启动**：Windows 上默认把 `claude` 解析到原生 `claude.exe`
  （shim 同目录 → PATH → `~/.local/bin/claude.exe`），显式 `--claude-bin` 保持原样并告警；
  `.cmd/.bat` 只能经 cmd.exe 执行、参数会被二次解析且超时只杀到 cmd.exe。子进程统一用
  `util.child_env` 去掉 `CLAUDECODE`、父会话 id、消息 socket/token 等变量，
  保留 `ANTHROPIC_*`、代理等用户配置，并把 `PWD` 对齐到 `cwd`。Windows 上没给
  `CLAUDE_CODE_GIT_BASH_PATH` 时从 PATH 推导 Git Bash（`util.git_bash_from_path`：逐个试 PATH 上的
  `git.exe`，向上找含 `cmd`/`mingw64`/`usr` 的 Git 根目录，取根下的 `bin\bash.exe`）并带上——
  命令行只认默认安装位置或 PATH 上第一个 git.exe 所在的 Git 目录，Git 装在别处、或从 Git Bash
  窗口启动服务（`mingw64\bin` 排在 `cmd` 前面）时托管会话会悄悄少掉 Bash 工具；推不出来就不带。
- **托管审批**：五档 `full`（全部允许，**默认，服务自动放行**）/ `ask`（询问）/ `auto`（自动）/
  `plan`（只读规划）/ `acceptEdits`（自动改文件），持久化在 `~/.claude/claude-sessions/approvals.json`；
  审批偏好文件不可读时禁止恢复托管；已有明确保存的模式优先，新建对话框里选的非默认档在 init 后绑定成会话偏好。档位与命令行权限
  模式的对应（`hosted.CLI_PERMISSION_MODE`）：`full`/`ask` → `default`，其余同名。启动时只在档位是
  auto/plan/acceptEdits 且用户 `--claude-args` 没给 `--permission-mode` 时追加 `--permission-mode`，
  并记 `Hosted.owned_cli_mode`（服务自己设过的命令行模式）；在线切换发 `set_permission_mode`，
  切回询问/全部允许时只在 `owned_cli_mode` 非空才发（发回用户给的模式，没给才是 `default`），
  不覆盖用户 `--claude-args`。`ask` 等待网页响应（`--permission-timeout` 默认 1800 秒，超时自动
  拒绝），`auto` 交给 CLI 权限模式；规划模式下 CLI 自己拦截非只读工具，网页只会收到 `ExitPlanMode`
  （已有的计划审批卡）与提问。CLI 每次权限模式变化都发 `system/status`（`permissionMode`）：
  按 `default → ask`、`bypassPermissions → full`、其余同名回写档位、持久化并广播 `hosted_approval`
  （表外的模式忽略；服务自己切换后 0.5 秒内的状态帧当作迟到的旧状态；`default` 不在询问与全部
  允许之间翻转——两档的区别只在服务是否自动放行）。`system/init` 的初始模式只记进
  `cli_permission_mode`（详情与 `/hosted/list` 的 `permission_mode`），不回写档位：那是用户设置的默认
  模式，不是变化（用户默认模式是 `bypassPermissions` 时“询问”与“全部允许”都不会有请求可问）。
  `full` 下 CLI 仍会为每次工具权限请求走 `can_use_tool`，服务在毫秒级自动放行；这类**瞬时交互
  不广播** `interaction_pending`/`interaction_resolved`，也**不登记**进待审批列表（用户看不到
  审批卡，广播只会让网页对每次工具调用弹「待审批」通知并响铃，登记则可能被快照渲染成卡）。
  例外：AskUserQuestion 的 `can_use_tool` 兜底在 full 下仍广播并等待用户作答——自动放行不能
  替用户回答问题。
- **没跑完的托管回合（续跑）**：`turn_ledger.TurnLedger` 把**正在执行**的托管回合登记到
  `~/.claude/claude-sessions/hosted-turns.json`（`{cwd, started_at, prompt（≤200 字）, approval,
  effort, model, hosted_id}`，键是会话 id）：开始执行时写——`started_at` 取执行时刻而不是提交
  时间，排队中的消息提交得比上一轮结束还早；命令行给出终态时销；进程退出、控制失败这些
  “被切断”的地方不销。启动时表非空打印 `[hosted] 上次运行有 N 个托管回合没跑完`。
  `Monitor.interrupted_info` 判断会话是否“被打断”（列表、详情与两路 SSE 快照的 `interrupted`
  字段，每次轮询都会调用）：表里有记录、没有活着的托管进程、没有别的 CLI 进程开着它
  （`sess.cli_live`：服务被硬杀后残留的托管进程会把正在跑的工具做完再退出，用户也可能已在
  终端里接着干）、且中断之后没有再正常收尾过回合（`max(last_turn_end_ts, last_end_turn_ts) >=
  started_at` 时销记录）。进程还活着时只返回 `None`、不动记录——销掉它，服务随后被杀就认不出
  这一轮了。续跑与忽略可带 `started_at` 防止旧面板误操作新回合。`POST /sessions/<id>/resume` 在预约 SID 时核对并销记录，再 `host_session(force=True)`（模型/审批档/思考档
  按会话保存的来；审批档没保存过就沿用那一轮实际用的并绑定成偏好），发 `core.RESUME_PROMPT`
  （先核对状态再从中断处继续，已完成的步骤不重做）；没续上（目录已删、启动失败）把记录放回去。
  接口返回 202 之后，续跑消息真正写进命令行之前进程就退出（参数非法、握手被拒、`--claude-bin`
  指错），或这条消息在那之前收尾（写失败、被取消、被接管），记录由
  `Hosted._restore_resume_source_locked` 放回（`resume_source`）；写进去之后记录归新回合的登记，
  不再放回。
  不自动续跑。转录已不在、没人能再续跑的记录在扫描里清掉（`_prune_turn_ledger`，登记不到
  `config.TURN_LEDGER_GRACE_SECONDS` 秒或进程还活着的先留着）。
- **思考档位（effort）**：仅托管会话；`POST /sessions/<id>/effort` 在线切换
  （control `apply_flag_settings` 的 `effortLevel`，`default` 传 null 回落模型默认），
  档位持久化在 `~/.claude/claude-sessions/efforts.json`，重托管 spawn 带 `--effort`（有档位时
  覆盖用户 `--claude-args` 里的同名参数）；在线切换失败不回滚保存，重托管后生效。
  托管进程 `system/init` 的 `slash_commands` 去前缀去重存入 Hosted，detail 返回 `commands`；
  发送框 `/` 单 token 输入时浮出提示面板（↑↓/Tab/Enter 补全、Esc 关闭），面板展开时
  Enter 只把选中项补全进输入框、不触发发送，收起后 Enter 才发送。新建会话页与未托管
  会话没有 init 广播，提示目录来自 `scan_slash_commands` 的静态扫描（`GET /commands?cwd=`
  供新建页、detail 在无活动托管进程时回退）：用户级 `<claude_dir>/commands` 与项目级
  `<cwd>/.claude/commands` 的 `*.md`（子目录映射 `name/sub`）、两级 `skills/` 下的目录型
  skill（含 `SKILL.md`，散装 `.md` 是知识库不算）、`installed_plugins.json` 里插件的
  `commands/*.md` 与目录型 skill（`plugin:name`，local scope 按 `projectPath` 匹配
  cwd）；内置命令不在文件系统上，仍要等进程 init 广播。结果按 `(claude_dir, cwd)` 缓存
  30 秒，前端另按 cwd 缓存。提示列表按 `localStorage` 的 `slash_cmd_freq` 次数降序排序
  （同频保持原顺序），计数只在发送返回 202 后记录首个 `/name`；localStorage 读写失败按空表处理。
- **默认模型与思考档位标注**：托管进程在 initialize 成功后、以及每次 `system/init`、
  `set_model` / `set_effort` 成功后异步发 `get_settings` 控制请求，只保存
  `applied.model` / `applied.effort`（`applied_effort_known` 区分未知与明确 null；不保留
  `sources` 等配置原文，按请求序号丢弃乱序旧响应）；`system/init` 的 `model` 记作
  `init_model` 兜底。detail 的 `default_model` / `default_effort` / `default_effort_known`：
  无会话覆盖时优先项目默认 → 生效 profile 默认模型/effortLevel → 托管存活的
  `applied_model`/`init_model`、`applied_effort` → `--claude-args` 的 `--model`/`--effort`，
  模型再退到会话最近回复的 `model`；`GET /cc-switch?cwd=` 响应保留 `default_model`/
  `default_effort`（只来自 `--claude-args`）并另给 `project_default_model`/
  `project_default_effort`（项目模型/项目 profile 默认 → `--claude-args`）。
  前端「默认」选项据此显示 `默认（<模型>）`、`默认（<档位>）` / `默认（模型默认）`，
  未知时保留原文案。配置下拉的 `项目默认（…）` 标签在项目默认未设置时显示当前生效的
  cc-switch profile（detail 与 `GET /cc-switch?cwd=` 的 `default_profile`：项目默认 →
  全局/项目/本地设置层生效 profile，`(modified)`/`(mixed)`/`(unknown)` 回退 local
  `current_profile`），新建页与会话页共用同一标签逻辑。
- **cc-switch 完整并入（profile / env / 管理页）**：`cc_switch.py` 是 cc-switch 的 Python
  完整实现，数据目录沿用 `~/.cc-switch/`（`base.json`、`private.json`、`profiles/`、
  `state.json`、`profiles.manifest.json`、`backups/`、`.write-lock`），不调用外部 CLI；
  内置模板在 `cc_switch_templates/`。移植了校验、base+profile+private 合并与 auth 规则、
  `modelSettings` patch、manifest 同步、`_ccSwitchManaged` 摘要清理、备份和 Git 忽略检查。
  网页管理页 `/profiles`（header「配置」）覆盖初始化/修改凭据、profile 新建/编辑/删除、
  base.json 编辑、内置同步、设为全局与状态展示；凭据只写不读，编辑区用占位符
  `__CC_SWITCH_KEEP__` 表示保留原值，回填只在服务端完成，响应/日志/错误不含 secret 原值。
  修改凭据时 Base URL 留空表示保持原地址（`keep_base_url` / `preserve_base_url`）；已有 `private.json`
  但 base 未初始化时状态带 `private_exists`，网页仍走替换确认流程补齐初始化；缺失生效 profile 时会话页
  配置下拉仍可切回项目默认或其他 profile；profile 摘要按文件状态缓存并在配置写入后失效。
  **解析优先级**：profile = 会话覆盖 → 项目默认 → 无；模型 = 会话覆盖 → 项目默认 →
  生效 profile 默认模型（patch 的 `model` 或 `ANTHROPIC_MODEL`）→ `--claude-args --model`；
  思考档位 = 会话覆盖 → profile `effortLevel` → `--claude-args --effort`。前几项通过
  `model_args`/`effort_args` 显式传入以压过静态 `--claude-args` 同名参数。profile 变化且请求
  未同时给 `model` 时，同一层模型覆盖清空。会话 profile 存
  `claude-sessions/profile-preferences.json`，项目默认（profile+model）存
  `claude-sessions/cc-switch-projects.json`。**env 启动**：解析出 profile 时
  `cc_launch` 按 cc-switch 规则合并 patch、`--claude-args` 里的 `--settings`（用户值覆盖
  profile，内联/文件均可）与 AskUserQuestion hook，写 0600 临时文件到
  `CLAUDE_DIR/claude-sessions/cc-switch-env/` 并以唯一 `--settings` 参数传给孩子进程；
  一次性消息结束/超时、托管退出/关闭/启动失败都清理（启动清扫 >24h 遗留），没有 profile 时
  保持原行为。切换配置/编辑 profile/改凭据/base/sync/global 会把受影响的存活托管标
  `needs_rehost`（不杀进程，新消息返回需重托的 409）；项目/会话切换时忙碌托管返回 409。
  列表页 cc-switch 面板只保留 local 持久应用，不提供 env 项目默认设置；composer 配置下拉按会话
  覆盖并联动模型选项，会话页在托管中禁用（先退出托管再切换）；profile 被删后启动给固定错误不回退，详情标 `effective_profile_missing`。
  **命令模式**：`pyproject.toml` 的 console script `cc-switch` 与 `monitor.py cc-switch` 入口都调用
  `cc_switch_cli.py`，直接复用 `CCSwitch` 的校验/文件锁/备份/Git 保护与 `cc_launch` 的临时 settings，
  覆盖 `init`/`sync`/`list`/`status`/`use`/`local`/`env`/`add`/`edit`/`remove`；
  `use`/`local` 支持 `--apply-template`（合并 base.json 的其余设置），切换/初始化/同步/删除后尽力
  `POST /cc-switch/invalidate` 通知运行中的看板（`CLAUDE_SESSIONS_URL` 或 `--url`，不可达静默跳过）；
  `status`/`env --print` 脱敏凭据，`env`/`local` 提示可能继承的下层设置键；`edit` 在 CLI 中按
  `$VISUAL`/`$EDITOR` 打开目标文件，`env` 退出时清理临时文件。
- **fast mode（`/fast`）**：仅托管会话，会话级、不持久化（CLI 自身语义即 "this session only"，
  与计费相关，重托管回到关闭）。CLI 在 SDK（stream-json）模式下默认 `sdk_opt_in_required`，
  opt-in 靠 flagSettings（`--settings` 或 `apply_flag_settings` control）里的 `fastMode: true`，
  且 `/fast off` 会把已注入的 opt-in 一并清掉——因此 `Hosted.set_fast(True)` 每次开启前都先用
  `apply_flag_settings` 重新注入（幂等），再经正常消息通道发 `/fast on|off`，切换结果以命令
  气泡呈现在对话里（可能附带模型切换到 Opus 的提示；`process_model` 不跟随，后续带模型的
  发送仍按原记录切换）。状态分两层：`Hosted.fast_mode` 记录服务侧开关意图（前端 checkbox 的
  数据源），CLI 在 `system/init` 与 `result` 帧上报的 `fast_mode_state`
  （off/cooldown/on）与 `fast_mode_disabled_reason`（开放集合）由 `_update_fast_mode` 跟踪、
  变化时发 `hosted_fast_mode` 事件，detail 投影为 `fast` + `hosted_fast_mode`，前端头部 chip
  显示 on/cooldown。两者分开是因为 state 混入了模型支持与账号可用性（模型不支持时
  `/fast on` 成功但 state 仍为 off），不能当开关用。
- **工作时发送**：非托管一次性消息进入 `Monitor.remote_queues`，上一条 `_run_job` 结束后自动
  派发下一条（每会话上限 32）。托管会话的消息**立即写入常驻进程 stdin**，不再等服务端等上一轮
  结束：CLI 自己维护命令队列，并在工具轮之间把新消息折叠进当前回合（absorbed_mid_turn）。
  initialize 声明 `rapidFollowupPreempt`，回合还没输出内容时新消息可直接接管当前回合
  （`system/turn_preempted`；被接管的 job 记为 done「已被后续消息接管」，不报中断失败）。
  模型相同的追发完全并发；请求模型与进程当前模型不同且正忙时，这条消息等服务端切模型，
  避免改掉正在跑的回合的模型。`Hosted.pending` 同时容纳已写入 CLI 的消息，
  `_claimed` 表示发送线程已领取、`_writing` 表示正在写 stdin（此窗口取消返回 409）、
  `_written` 表示已交给 CLI。
  网页发送等待审批模式保存成功，并按当前面板与最新托管身份提交（`expected_hosted_id` 不一致返回 409，null 要求一次性）。
  网页发送按钮在 POST 进行中防重复点击，运行/排队中仍可继续发送；“托管（常驻进程）”
  默认勾选，网页发送始终以 `force` 绕过 working 检查（不再提供勾选框）。新建会话的托管模式也会把
  对话框里的审批选择作为首轮 `/hosted` 的 `approval` 提交。
  同 SID 启动时先预约、失败释放，退出进程注册表保留最近 32 个。已 completed 等待迟到结果的消息移出执行槽，旧结果不得清理新回合。
  回合生命周期以 `command_lifecycle` 为准，`result` 作为旧版兜底；
  `queued/started/running/released` 是非终态，只有
  `completed/cancelled/discarded/refused/dropped` 结束回合。`result.user_message_uuids`
  列出该回合消费的全部消息，用于批量收尾；同一回合只发一次 `hosted_turn_done`。
  这些字段属于 CLI 的 `@internal` 协议：initialize 被旧版明确拒绝时退回基础 initialize；
  没有 uuid 列表时按提交顺序认领 result；旧版 CLI 只会退化为 CLI 内部排队，发送仍可用。
- **图片消息**：`/message`、`/new`、`/hosted` 接受可选
  `images: [{"media_type", "data"}]`（纯 base64），`message_content` 统一校验并生成
  文字在前、图片在后的 content blocks；托管直接写数组，一次性消息为此切到双向
  stream-json（`--verbose`），逐行读取 stdout 并以最终 `result` 事件收尾。
  支持 PNG/JPEG/GIF/WebP，每次最多 8 张、单张原始数据 3.75 MiB、合计 20 MiB，
  job/队列只保留文字与图片数量摘要，不复制 base64。网页支持选择/粘贴、缩略图和纯图片发送，
  附件读取按会话串行并在 pending 时禁发；202 后按提交项身份清理，保留后续新增附件。
- **队列查询与单项取消**：`GET /sessions/<sid>/jobs` 投影执行、等待及最近终态；取消只对
  尚未开始的消息生效——还没写入的从本地队列移除，已写入 CLI 队列的用
  `cancel_async_message`（`message_uuid` = job 的 `command_uuid`）撤回，CLI 回答
  `cancelled:false` 或 job 已被领取/正在执行时返回 409；取消排队项不计 turns、不发 turn_done。
  中断发送 `interrupt` 时带 `cancel_queued:true`，同时清空本地未终态消息。
  非托管 job/队列归 `Monitor.lock`，托管归 `Hosted.ready`；注册表与终态历史归 Monitor，
  嵌套锁仅允许 Hosted → Monitor。全部活动 job 保留，全局只保留最近 100 个首次终态，
  每会话最多返回其中 20 条；`started_at` 保持提交时间语义。队列和历史不跨服务重启恢复。
  `queue_changed` 仅提示刷新，GET/轮询负责对账；前端按 job ID 和提交 token 隔离反馈。
- **项目星标**：`ProjectStars` 独立原子保存 `project-stars.json`
  （`{"version":1,"starred":[路径],"revision":N}`；旧文件缺少 revision 时按 0 读取），
  按看板展示的项目路径字符串匹配；星标路径即使项目暂无会话也保留，重新出现后自动恢复置顶。
  侧栏在组内仍按项目名固定排序，星标项目整组排到最前。
  `revision` 只在成员实际变化时递增，GET/POST 响应、SSE 事件与全局快照都携带它；
  前端的 `applyStarredState` 只接受更高版本，乱序旧响应不能回退新状态。
  乐观更新失败时回滚到 `starredConfirmed`（最后一次服务端确认的集合），
  不是本次操作的逆操作；错误写进全局 `#err`。星标处理只调用 `refreshProjectOrdering`
  重排侧栏及待处理/托管列表，不触发会话详情或消息重新拉取。
- **会话整理**：`SessionMetadata` 独立原子保存 `session-metadata.json`，按 sid 存别名、置顶、
  归档及持久递增 revision；不改转录标题或扫描缓存。HTTP/SSE 使用统一元数据投影，前端按
  `metadata_revision` 合并，旧响应不能回退新设置。归档只影响默认列表，不停止任务、不删转录，
  直链及恢复保留；全局待审批来自完整会话集，包含已归档会话。
- **流式文本与思考/工具预览**：托管进程带 `--include-partial-messages`；`stream_event` 的
  `text_delta` 按 job 聚合，约 80ms 节流发 `turn_delta`（transient，不进 recent/webhook），
  回合结束发最终文本并清空。`thinking_delta` 发累计全文、`input_json_delta` 只累积不发：
  思考与工具调用通过 transient `stream_part` 事件（start/delta/done，按 id 幂等）在网页
  底部预览，思考结束约 1 秒后自动折叠，工具参数在 `content_block_stop` 后一次性展示
  （不播半截 JSON，官方 Claude Code 同样等参数完整）；转录落盘后前端按 `tool_use_id` /
  思考文本对账移除预览。
- **命令的实时输出**：stream-json 没有工具执行输出的增量帧，但命令行开始执行一条命令时发
  `system/task_started`（带 `task_id` 与 `tool_use_id`，比工具调用晚两三秒），执行期间把输出
  实时写进 `<CLAUDE_CODE_TMPDIR 或系统临时目录>/claude/<项目哈希>/<会话 id>/tasks/<task_id>.output`，
  结束时发 `system/task_notification`（后台任务另有 `task_updated`，其终态不一定伴随
  notification；前台命令结束后输出文件被清掉）。`tool_tasks.ToolTaskTracker` 每个托管进程一个：
  只跟 `task_type` 缺省或为 `local_bash` 的任务，一个跟读线程每 0.5 秒只读新增字节、每个任务只留
  末尾 8192 字符，文本变化时以 transient `tool_output` 发**累计末尾**（每任务最多每秒 2 次；字段
  `{hosted, job, tool_use_id, task_id, name, input, description, background, text, bytes, lines, done,
  status}`）；结束帧补读一次再发 `done`，回合结束丢弃该回合还没结束的任务，进程退出停线程。
  解码先按 UTF-8 严格解，到出错位置只解出过 ASCII 就改用 gb18030；去掉 ANSI 转义序列。落后超过
  1 MiB 时跳到文件末尾只读最后一段，跳读时换掉解码器并清空转义缓冲（旧状态属于被跳过的那一段）。
  找不到输出文件（10 秒内）就安静放弃。详情接口与会话级 SSE 快照带 `live_outputs`（登记中的
  任务，每项同事件），中途打开页面、SSE 断开时靠它兜底；`Hosted.info()` 的 `live_tasks` 是数量。
  终端里跑的会话没有 stdout 可听，不覆盖；子代理内部的命令不在主进程的输出流里。
- **网页问答**：托管启动时用内联 `--settings` 注册 AskUserQuestion 的 PreToolUse hook，
  command 为 `python monitor.py hook --port <port> --token <token>`；
  `/hook/PreToolUse` 只接受回环地址和每次启动随机生成的令牌。若用户已通过
  `--claude-args` 提供内联 `--settings`，会把 hook 合并进去；指向文件时跳过并提示。
  hook 客户端用二进制 stdin/stdout（避免 Windows 代码页问题）并绕过 HTTP 代理。
- **前端实时更新**：事件取号与非阻塞投递串行化。EventSource 全局 + 单会话两路，按连接实例维护 `seq`；连接先收 `snapshot`，
  断线重连后全量对账；SSE 事件触发节流刷新，保留定时轮询兜底。
  托管限流状态在会话卡片/头部显示 chip（`resets_at` 过期自动隐藏）；`/clear` 后收到
  `hosted_session_switched`，等新会话被扫描进列表再自动切换视图。
  对话只加载最近 100 条，消息列表顶部按钮加载更早；`cursor` 记录已加载末尾，
  服务端前插旧块时用响应里的 `shift` 调整，避免增量漏消息。同面板刷新**有新消息到达时**会连同
  它前面的 20 条一起重取、用服务端的当前版本替换本地：工具结果是事后合并进同一条消息的（长命令
  尤其明显），只追加新消息的话已加载的那条工具消息永远补不上结果，回合一结束卡片就停在
  “待结果”；重取按消息身份对齐（`msgKey`：角色、时间戳、首个片段的 `tool_use_id` 或类型加文本
  前缀），别的页面「加载更早」挪动了服务端下标时不插重复、不丢窗口开头的消息，`start` 随之校正；
  重取请求被拒（超时、断网）或对不上时退回只追加；算出的窗口起点为负（本地窗口前段已被并入更早
  的条目）时按截断处理，重取最近一页（`resetToRecent`，与截断分支共用）；消息响应的 `generation` 改变则重取最近页，待结果工具通过 `reconcile` 与 `updates` 按 ID 对账，结果单独落盘也可更新。
正在执行的命令有一张实时输出卡（`applyToolOutput`，挂在同 `tool_use_id` 的流式预览块上，没有就
自建）：累计末尾只前进不回退，输出块限高内部滚动、贴底时跟底；`tool_use` 行在命令执行期间
就已落盘，所以**命令结束后**才与转录对账。详情与快照的 `live_outputs` 只增不删，唯一的例外是
比本地条目更新的列表里连续两次没有它就标成已结束（SSE 断线期间错过了结束事件）。
- **通知与连接健康**：SSE 慢消费者队列满时标记 `overflowed` 并断开连接（不再静默丢事件），
  客户端重连走 `snapshot` 全量对账；keepalive 为无 id 事件帧（15 秒，游标粘性不受影响），
  前端看门狗 90 秒无帧重建连接、回前台 45 秒检查（系统睡眠/网络切换造成的假死无错误事件），
  后台不做定时重连。提醒（header 🔔 开关存 localStorage `notify`；权限在用户手势里申请，被拒或浏览器不支持时开关仍可开）
  只由实时 SSE 事件驱动，按页面是否可见分流：隐藏时发浏览器通知（需通知权限），可见时显示站内提示条
  （body 顶层 `#toasts`，宽屏右下角，窄屏横向撑满；会话视图里让到发送区及其上方状态胶囊之上、距其顶边
  8px——位置按坐标算并在每次显示前重算，显示期间用 `ResizeObserver` 盯着发送区与状态胶囊，
  尺寸一变就跟着变；窄屏再叠加键盘高度；最多 3 条、6 秒消失、点击跳到对应会话，
  可用高度不够时从最旧的起整条移除（按布局位置量，入场位移不算）、顶部始终给会话头留出一块；
  容器是 `aria-live="polite"` 的常驻播报区，只有新入场的提示条带 `role="status"`；
  正开着的会话不提示，关掉开关立即清空），两条通道共用短回合阈值与冷却（新回复 `turn_finished` /
  待审批 `interaction_pending` / 失败 `hosted_turn_done`、`remote_message_done`，
  按 kind+sid+id 5 秒冷却去重，覆盖两路重复投递），
  重连对账与轮询不补发，点击通知聚焦并 `navigate` 到对应会话；
  无 Service Worker/推送/唤醒锁，系统睡眠零干预，睡眠期间错过的事件只更新看板不补通知。
  短回合过滤：`turn_finished` 与 `hosted_turn_done` 带 `duration`（回合秒数），
  **提示音**（`playChime`）：同一道闸门之后，三类提醒在页面开着时都播放 Web Audio 现场合成的
  提示音（不引入音频文件；新回复上行双音、待审批三连音、失败下行三角波），页面可见与隐藏
  都响；隐藏时的浏览器通知在提示音确实播出后带 `silent`，免得和系统默认音叠在一起。
  连发时排在前一个后面播，待播最多 2 个。浏览器要求页面上有过点击或按键才允许出声
  （`unlockAudio` 挂在 🔔 点击、文档的 `pointerup`/`keydown`/`click`/`touchend` 与试听按钮上）：
  刷新后还没点过页面时不出声，隐藏通知保留系统声音；音频未启动时事件进队列、只发起一次
  `resume()`，成功后按序播、被拒则清空（多个事件各等各的会叠成一团）。原因写在 🔔 的悬停
  提示与「系统」浮层里（`soundStateHint`：「点一下页面或按试听以启用提示音」）——浮层只能
  靠点击打开、而那次点击本身已启动音频，所以真正看得到提示的地方是悬停。
  浮层另有提示音开关（`notify_sound`，默认开）、音量低/中/高（`notify_volume`，默认高）与
  三个试听按钮（试听不受提醒开关限制）。
  系统面板可选 10/30/60 秒阈值（localStorage `notify_min_duration`，默认 30），
  仅过滤新回复类通知，待审批与失败始终提醒。
  标题栏显示 `(未读+待审批数)` 前缀（`updateDocTitle`）。
- **URL 路由**：看板视图与地址栏同步，`/p/<项目路径>` 是项目列表，
  `/p/<项目路径>/s/<会话ID>` 是对话，`/p/<项目路径>/new` 是新建；项目路径保留目录层级
  （反斜杠归一为 `/`，冒号保留，仅转义空格等特殊字符），旧的整体编码链接仍可解析。
  `/pending` 为全局待处理会话列表（header「待审批 N」徽章入口），只导航到原审批详情、不复制表单；
  `/hosted` 为托管会话列表页（进程 JSON 走 `/hosted/list`；header「托管 N」徽章入口，点击卡片进对话）；
  `/usage` 为用量面板（header「用量」按钮入口），数据来自 `GET /usage/stats`；
  `/profiles` 为 cc-switch 配置管理页（header「配置」按钮入口）；会话列表页 cc-switch 面板只保留
  local 应用（不提供 env 项目默认设置），发送框配置下拉按会话覆盖并联动模型选项。
  `GET /pending`、`GET /hosted`、`GET /profiles`、
  `GET /p/...` 与 `/` 一样回退渲染同一 SPA 模板。导航统一走 `navigate`（`pushState`），
  首页自动选中项目时用 `replaceState` 避免多余历史记录；`popstate` 重新解析地址并恢复视图。
  会话页「返回」回到进入来源：`navigate` 从非会话视图进入会话时把旧视图存进
  `sessionReturn`（托管/待处理/项目列表），返回按钮按它导航、标签随来源动态化
  （「返回托管列表」等）；会话间切换（`/clear` 换 sid）不覆盖来源，直链或整页刷新
  进入没有来源（内存态），回退默认项目列表。

### 前端

`templates/index.html` 是自包含 SPA：左侧项目列表、右侧会话卡片/对话视图，
对话用 marked + DOMPurify 渲染 markdown（用户气泡 / 助手 markdown / 可折叠工具结果与 diff），
消息按连续角色分组渲染：`renderConvList` 按组内容签名复用未变化的 DOM 节点，
markdown/DOMPurify 只处理新增或变化的组（无 DOM 原语的环境退回整段 HTML）。
消息内 AI 写的文件链接在线预览：消息组 DOM 新建时 `rewriteConvLinks` 把无 scheme 的
相对 href（含 `../`、盘符、`file:///`）按**会话 cwd** 解析成绝对路径
（`localPathFromHref`，盘符先于 scheme 判定），重写为 `/view?path=` 新标签打开；
行内 code 里写出的路径（`F:\...\a.png`、UNC、POSIX 绝对、`./`/`../`，以及不带前缀的
多段相对路径 `videos/a/build/x.mp4`，文件名带空格也行）同样预览——
`rewriteCodeFileLinks` 把 `<code>` 原地包进 `<a class="filelink">` 保留灰底样式，
无扩展名片段（`text/html`）、单段文件名、命令行（首个空白分隔的词不含 `/`，或带 `-`
开头的参数，如 `node --test tests/x.js`）、协议 URL、代码块和已在链接里的 code 不动，
`codePathFromText` 还会剥掉 `:42`/`#L12-L20` 行号引用；`file://` 的 host 形式按 UNC
解析（`file:///F:/x` 与 `file:///home/x` 仍按本地路径），预览页的 markdown 渲染应用同一规则；
浏览器错误解析出的遗留地址由 `renderMain` 兜底——`<已知项目>/s/<相对文件路径>` 多段
形态走 `routeFileUrl`，`/s/README.md` 这类带扩展名单段按 `looksLikeFileName` 同步判定
（会话 ID 均为 UUID / `parent::agent-hash`，永不带点号，零探测请求）直接跳预览。
自动刷新间隔存在 localStorage；对话视图增量刷新并保持滚动位置。路径解析由 `static/local-path.js` 共用，Markdown 依赖缺失时只展示转义纯文本。
对话视图是聊天窗口布局（`main.convview` 纵向 flex，类由 `renderMain` 进入/离开会话视图时
显式切换，不依赖 `:has()`）：固定头部单行（返回与标题同行，
cwd 与「对话 N/M」计数并入概览折叠 `overviewHtml`——summary 一行摘要、展开完整统计），待审批
卡片在其下；顶部区 `.conv-top` 限高 `60vh` 内部滚动（`main` 是 `overflow:hidden`，
不限高会让长审批卡片的底部按钮被裁掉），`#conv` 滚动区按旧→新渲染消息，
发送区固定底部。进入会话滚到底部；增量刷新贴底时自动跟底、翻看历史时不打扰；加载更早
按高度补偿保持视野。置顶/归档/别名不在会话页显示，只在外层列表卡片操作（别名暂无前端入口，
后端 API 保留）。发送队列摘要内联为模型选择行右侧的 chip（`#queue`）：无执行/等待且无错误/通知时隐藏，
仅 chip 文字可点击（不做悬停/聚焦自动展开，键盘 Enter/空格等价于点击），详情浮层是 body
顶层的 `#queuepop`（`position:fixed` 按 chip 矩形定位并夹紧视口，滚动/ resize 重定位）：
不随 `main` 的 overflow 裁剪、也不被侧栏遮挡；点击展开/收起，外点或 Esc 收起，
取消按钮、最近结束折叠在浮层内（点击兼容触屏）。
发送框「模板」按钮打开 body 顶层 `#tplpop`（`role="dialog"`，模式同 `#queuepop`/`#syspop`，
按 `visualViewport` 夹紧可见区域）：支持搜索、插入光标处、保存当前输入、编辑/删除；浮层内点击
会重渲染导致事件目标脱离 DOM，用 `tplPopClickInside` 豁免本次外点关闭；离开会话视图或重建面板
时收起。保存/删除期间按钮禁用防重复提交；列表预览只渲染前 240 个码点，搜索/插入仍用全文。
窄屏（≤768px）发送区次要控件（审批/思考/发送选项/托管）收进 ⚙ 浮层——`composer-extra`
桌面 `display:contents` 原样展开、控件 DOM 不移动；textarea 压两行，头部隐藏 cwd。
模型选择行强制单行（`nowrap`）：隐藏「模型选择」标签文字、select/自定义输入可收缩、
状态与队列 chip 单行省略并右对齐；发送/图片/模板/中断/⚙ 按钮同样收紧内边距保持一行。
窄屏顶部同样压缩：全局 header 隐藏「自动刷新/间隔/系统」文字与更新时间
（保留 `aria-label`/`title`），列表页用 `.hdr-break` 让托管/待审批/通知/系统徽章换行成两行；
**会话视图（`body.insession`）里徽章与通知/系统按钮一并隐藏、header 回到一行**（列表页均可达，
断连提示 `#connbadge` 仍会临时占行）。会话头「返回」「托管中」只留图标，概览摘要只显示对话数、
消息数、子代理与任务，模型/分支/token 留在展开面板（摘要项带 `ov-*` 类名，分隔符在项内，
隐藏后不留悬空「·」）。窄屏另有**沉浸模式**：会话头 ⛶ 按钮（仅窄屏渲染）切换 `body.zen`，
隐藏全局 header 与概览折叠行、消息区最大化；偏好持久化在 localStorage `zen`，由 `applyZen`
在 `renderMain` 切换 `convview` 后同步——仅会话视图生效，返回列表自动退出、重进自动恢复。
偏好与视觉态解耦：点击 token chip 展开概览只是**临时退出**（`zenSessionOff`，不落盘，
轮询刷新不翻回），离开会话视图或手动点 ⛶ 即失效，重进仍按偏好恢复；⛶ 按钮点亮与
aria 状态绑定当前视觉态。另有**降噪模式**：会话头 ≋ 按钮切换 `body.quiet`（偏好存 localStorage `quiet`，
仅会话视图生效，与沉浸模式互相独立）。可隐藏元素在渲染时打好标记——"完成"的工具卡、全部完成的同名
工具组、成功的独立工具结果与备注带 `data-qhide="1"`，降噪后没有可见内容的消息块带 `data-qempty`——
切换只改 body 类，不重新渲染、不重新解析 Markdown；运行中、失败、未完成、待结果的工具卡，
以及 Agent 卡、提问与审批卡、错误、文本、图片、思考、压缩标记、命令气泡始终可见。
`autosizeComposer` 的输入框增高上限窄屏降为
视口 25%（桌面 40%），长草稿不再吞掉近半屏消息区。
所有设备的会话页发送框均常驻底部，滚动消息时不隐藏、不回弹，也不因滚动停止强制顶底。
发送状态（发送中/排队/处理中/已完成/失败）显示为输入区上方的浮动胶囊，不占布局高度；
没有发送任务时同一胶囊显示 `activity`（执行工具/等待模型/重试中）与已持续时长，
本地每秒刷新。「已完成/已取消」约 4 秒后自动消失，失败等错误保持显示。
会话头部 `#apierr` 按错误类型显示「无法连接模型服务 / 限流 / 异常 / 鉴权失败」，
带重试次数与倒计时；SSE `api_error` 即时更新、正常回复清除。`visibleApiError` 只在
working 或失败后 180 秒内把错误顶在头部，更早的历史失败留在对话里、不再伪装成当前
故障（避免打开旧会话时误以为服务仍不可用）。列表卡片另显示「模型重试」chip。
`turn_finished.api_error` 按失败通知（带 `error` 文本），不算新回复；
`hosted_api_retry` 直接使用后端归一化的 `text/kind`。托管流式气泡在收到工具调用
（`content_block_start` 的 tool_use）时清空，避免旧文本一直停在「助手正在输入…」。
发送区提供中断按钮、审批
模式选择与思考档位（effort）下拉（托管中 onchange 即切，未托管保存待下次托管生效；新建页未勾选
托管时禁用）与 fast 开关（仅会话页渲染，未托管禁用；切换失败回滚勾选，结果看对话里的命令气泡）；
审批下拉五档（默认 `full`；SSE `hosted_approval` 到达时下拉跟着命令行实际生效的档位变），发送按钮在
托管会话运行/排队期间保持可用。被打断的会话（详情的 `interrupted`）在卡片上标「被中断」，会话头
审批卡之上有横幅（`renderInterrupted`：时间与当时的提示词摘要，「重新托管并续跑」「忽略」；请求
进行中两个按钮禁用，失败原因写进横幅）。状态行 `#sendst` 的瞬时提示（`flashSendSt`）显示期间，
每秒的例行刷新（`updateSendSt`）不覆盖它，发送状态与图片错误优先；中断、审批/思考档位/fast 保存、
退出托管的失败原因也走瞬时提示（8 秒），提示记下所属面板，输入区被重画、状态行换了节点时由例行
刷新把文字补回。会话页和新建会话页共用
同一个 `composerHtml` 输入对话框；输入框下有斜杠指令提示面板（`wireCommandHints`，目录来自
detail 轮询的 `commands`，非托管会话回退静态扫描），`<details>` 的展开状态按稳定 key 记录在 `detailsOpen`，
自动刷新/整页刷新后恢复（`sessionStorage`）。子代理折叠区与会话卡片显示运行中数量
（条目带状态圆点，运行中在前）；发送后对话末尾有本地回显气泡（`pendingEcho`：202 后显示
服务端打码的正文，气泡头按任务状态标「排队中 / 处理中」——命令行已收下消息、只是还没处理到
它，不再停在「发送中」；回包没有正文时只显示固定占位；转录出现对应角色的 user 消息或
command part 后退场，失败标红；连续追发时未落盘的回显按发送顺序全部显示、各自落盘后逐条
退场——最新一条正常完成时整条链一起清（更早的必然已处理），被取消时只摘它自己）；斜杠命令渲染为命令气泡（输出折叠），
状态行显示"正在执行命令 /xxx…"。工具卡由 `TOOL_VIEW` 注册表驱动（按 Bash/Read/Edit/Grep/
Agent 等给出摘要、类别色、状态与 diff 统计），运行中的卡默认展开、结果到达后自动收回
（`detailsOpen` 用 `:running` 后缀隔离两阶段记忆，历史卡仍折叠），连续同名工具折叠成一组；
成功的 Read/Grep/Glob 结果默认不展开。消息头提供复制按钮，图片点击打开全屏灯箱；SSE 断开时 header 的
`#connbadge` 显示重连提示。模型行内的 `#tokchip` 显示上下文 token（悬停提示与详情概览另列子代理用量），
点击展开概览；数值取最新一条 assistant usage 的四通道合计，会话 SSE 的 `assistant_message` /
`turn_finished` / `context_compacted` 到达即直推（迟到的详情不能覆盖，压缩后允许变小）。压缩成功后到
下一条回复之前没有 assistant 行：`system/compact_boundary` 带的 `compactMetadata.postTokens`（CLI 的
统计，不含系统提示与工具定义，比下一条回复的实际用量小）先让数值降下来，下一条回复的 usage 照常覆盖；
字段缺失或非法（非正整数）时保持原值。会话卡、概览摘要与侧栏项目合计的「输出 X tok」都是主对话加子代理。
移动端用 `visualViewport` 计算 `--keyboard-height` 收缩 body，输入框按内容自适应高度，
避免 iOS 键盘遮住发送区。
消息草稿按会话/新建项目隔离，仅存页面内存；发送响应只消费提交时版本，异步回调不能清空
其他面板或后续编辑的草稿；复用旧会话 DOM 时也要同步过期草稿版本，避免显示内容与待发送内容不一致。
新回复提示只依赖 `last_turn_end_at` 高水位推进，首次见会话只建基线，不以 `stale` 或工具结束
判断完成；消息展示水位覆盖已观察完成水位且页面可见才视为已读，旧响应、分页未追完或加载失败
不能消费新回复提示。对话加载还需请求实例与导航代次守卫，过期响应不能回退消息 DOM 或解除新请求锁。
会话详情与消息请求用带超时的 `fetchT` 并同时发起、分开等待：消息失败不拖垮会话页，
框架照常渲染、失败内联显示在消息区并随下一轮刷新自动重试；已渲染消息的刷新失败保持原样。
新建会话持续核对服务端 SID 校正；源提交槽清理与目标槽接管分开，不覆盖目标的新提交或抢回用户导航。
新建回显沿用点击提交时的时间与消息窗口，SID 发现/校正不能重置它们。
列表搜索只匹配已有会话元信息，条件按项目保存在内存；工具栏节点保持稳定，刷新只更新结果区，不打断焦点
或输入法。草稿、未读及搜索条件随整页刷新清空；别名/置顶/归档由独立元数据持久化。
归档范围与原搜索/状态条件取交集后稳定按置顶分组，组内保留原顺序；详情标题软更新，不重建输入区。
待处理页和队列摘要均不能因查看、取消或整理操作提前清除新回复提示。
header 右侧「系统」按钮弹出 `#syspop` 浮层（模式同 `#queuepop`；比视口高时——手机横屏、320×568——限高 `100dvh` 内部滚动，底部的电源按钮不会落到视口外）：CPU/内存利用率条形图、展开期间 3 秒自动刷新，底部重启/关机/睡眠经 `window.confirm` 二次确认后 POST；定时睡眠行按 `sleep_timer_remaining` 切换（未设定：预设下拉（30/60/120/180 分钟）+ 设定按钮，已设定：剩余时间 + 取消），轮询重写 innerHTML 时保留用户选中的预设值。另有「干活时推迟睡眠」开关（`#keepawake`）、短回合通知阈值（`#notifymindur`）与残留进程区块（`orphansHtml`，逐个/全部结束均 confirm 后 POST）。
header「用量」按钮打开 `/usage`（`view.usage`，与待审批、托管列表同类）：按天、模型、项目三张表汇总
四个通道与缓存命中率（命中率 = 缓存读 ÷（输入 + 缓存读 + 缓存写）），时间范围 7/14/30 天或全部
（服务端按 `?days=N` 过滤，三张表同步；选择存 localStorage `usage_range`），每 10 秒重新取数、
离开即停；重新取数时保留现有内容、降低不透明度。数据签名（`JSON.stringify(usageData)`）没变就
不重画；变了只换数据区 `#usagebody` 与状态位，标题与范围下拉留在原处，提示框重新锚定到同一位置的
条形（原来有键盘焦点的把焦点移过去）；空壳之后（首次进入、取数失败）一律整块画。
每行一根 8px 的细分段条（缓存读 / 缓存写 /
未命中输入，长度是本行提示词总量相对本表最大值，为 0 的段不画），数字在旁边的单元格里；
命中率是计量条加百分比，不按好坏着色。颜色固定（浅色 `#257de0` / `#f47230` / `#00b894`，
深色 `#338ced` / `#e76624` / `#00a888`，已过色盲与对比度校验），文字不上系列色。条形可悬停、
可 Tab 聚焦（触屏点按），提示框用 `textContent` 写入、数值在前，滚动时跟着条形重新定位；
数字表头与数据靠右、条形从左边基线起画；窄屏隐藏「输出」「缓存写」两列并收紧列距，按天表
不用滑动就能看到命中率（长项目名在表格内部横向滚动）。接口还没补齐时标「统计中」，取不到时
显示原因。
