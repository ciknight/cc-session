<div align="center">

# Claude Sessions

**你的 Claude Code 会话指挥中心。**

集中监控所有项目，随时了解 Claude 正在做什么，在浏览器里处理审批并推进对话——全部汇集在一个实时网页看板中。

[在线文档](https://ciknight.github.io/cc-session/zh-CN.html) · [English](README.md) · [简体中文](README.zh-CN.md)

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Managed with uv](https://img.shields.io/badge/managed%20with-uv-6C4CF1)](https://docs.astral.sh/uv/)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](#贡献)

</div>

## 为什么选择 Claude Sessions？

Claude Code 很擅长执行任务，但同时运行多个会话后，管理本身就成了难题：哪个还在工作？哪个需要审批？那个子代理完成了什么？之前的长对话又去了哪里？

**Claude Sessions 把这些答案集中到一个地方。** 它监听已有的 Claude Code 转录文件，将它们变成按项目组织的实时看板，并让你直接在浏览器中继续对话或启动托管会话。

- **全局状态一目了然** —— 会话按项目分组，清晰区分工作中、空闲和 stale 状态。
- **真正了解执行过程** —— 查看消息、工具调用、diff、任务、子代理、模型、Git 分支和 token 用量。
- **让工作持续前进** —— 发送追问、在 Claude 忙碌时排队消息、中断当前回合，或创建新会话。
- **复用常用提示词** —— 提示词模板保存在服务端，任意设备都能一键插入发送框。
- **始终保留控制权** —— 在浏览器里处理权限请求和 `AskUserQuestion` 提问。
- **在可信网络内随处使用** —— 响应式界面同时适配桌面和手机，通过 SSE 实时更新。
- **方便二次开发** —— 通过 JSON API、SSE 事件流或可选 webhook 接入自己的工具。

## 核心功能

| 能力 | 你能获得什么 |
| --- | --- |
| **实时会话看板** | 自动发现会话、增量更新、项目分组、项目星标置顶、搜索、筛选、新回复提示、会话置顶、别名和归档。 |
| **完整的对话视图** | 在易读的聊天界面中查看 Markdown 回复、用户消息、图片、工具结果、diff、任务清单和子代理活动。 |
| **常驻托管会话** | 常驻 `stream-json` Claude 进程，支持流式文本、图片附件、追问排队、模型选择、思考档位和中断。 |
| **灵活的审批方式** | 每个托管会话可选择网页审批、交给 Claude CLI 权限模式，或自动放行。 |
| **大型历史记录也高效** | 增量解析 JSONL、持久化扫描缓存、冷启动时多进程并行回填、子代理懒加载，以及按需分页的消息窗口。 |
| **自包含前端** | 前端依赖全部本地提供，不依赖外部 CDN；后端仅使用 Python、Jinja2 和 psutil。 |
| **提醒与提示音** | 新回复、待审批和任务失败的提醒：页面可见时显示站内提示条，隐藏时发浏览器通知（支持短回合过滤），并播放专门的提示音；标签页标题显示未读与待审批计数。 |
| **系统面板** | 查看宿主机 CPU 和内存，提供睡眠、定时睡眠、重启操作，以及干活时推迟睡眠（Windows）和残留进程清理。 |
| **cc-switch 集成** | 内置完整的 cc-switch 功能（初始化、凭据与 profile 管理、同步、全局/local 切换、编辑/删除），并支持按项目/会话用 env 方式选配置和模型；另有 `cc-switch` 命令模式（`init/sync/list/status/use/local/env/add/edit/remove`，支持 `--apply-template`），不依赖外部 CLI。 |

## 快速开始

### 环境要求

- Python **3.9+**
- [uv](https://docs.astral.sh/uv/)
- 如果需要发送消息或托管会话，请安装并配置好 [Claude Code](https://code.claude.com/)

只监控已有转录不会启动 Claude，也不会消耗模型 token。远程发消息和托管会话沿用你现有的 Claude Code 配置。

### 启动服务

```bash
git clone https://github.com/ciknight/cc-session.git
cd cc-session

# 仅限本机使用的推荐启动方式
uv run monitor.py --host 127.0.0.1
```

打开 **http://127.0.0.1:8765**，已有的 Claude Code 会话会被自动发现。

如果需要在可信的局域网内访问看板，可以使用默认监听地址或显式指定：

```bash
uv run monitor.py --host 0.0.0.0 --port 8765
```

> [!WARNING]
> 服务**没有身份认证**。它可以向 Claude 发送消息、修改设置、批准工具调用，并执行宿主机电源操作。切勿暴露到公网或不可信网络。详见[安全说明](#安全说明)。

## 选择适合你的使用方式

| 模式 | 适用场景 | 工作方式 |
| --- | --- | --- |
| **监控** | 观察终端中已经在运行的会话 | 增量读取 Claude Code 转录文件，不修改原文件。 |
| **一次性消息** | 偶尔从浏览器发送追问 | 每条消息运行一轮 `claude -p --resume`，按会话自动排队。 |
| **托管会话** | 长时间、持续交互的任务 | 保持常驻 Claude 进程，支持流式输出、消息排队、审批和实时控制，命令执行期间网页实时显示它的输出末尾；忙碌时的追问会立即交给 CLI，在工具轮之间被吸收，无需等整轮跑完。 |

托管已有会话前，请先退出它原来的终端进程，避免两个进程同时写入同一会话。
忙碌时追问的即时吸收依赖较新的 Claude Code CLI；旧版会退化为 CLI 内部排队，发送仍然可用。

托管会话默认使用 **`full`** 审批模式，会自动批准权限请求。如果希望逐条审查，请在会话页切换为 **`ask`**；选择 **`auto`** 则交给 Claude Code 自己的权限模式处理；**`plan`** 是只读规划（计划以审批卡的形式送到网页）；**`acceptEdits`** 自动放行文件修改。`ask` 只会看到 Claude Code 自己会询问的请求：放行规则或 Claude Code 设置里的 `bypassPermissions` 默认模式下，不会有请求到达审批卡。

服务在托管回合没跑完时退出：重启后该会话标为**被中断**，会话页提供「重新托管并续跑」（重新托管并发一句续跑提示）或「忽略」。不会自动续跑。

## 配置

常用示例：

```bash
# 更换端口，并将 10 分钟无更新的会话标记为 stale
uv run monitor.py --port 9000 --stale 600

# 将会话事件转发到另一个本地服务
uv run monitor.py --webhook http://localhost:3000/hook

# 向 Claude 子进程传递额外参数
uv run monitor.py --claude-args "--model sonnet"
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--host` | `0.0.0.0` | HTTP 监听地址。仅限本机访问时使用 `127.0.0.1`。 |
| `--port` | `8765` | HTTP 监听端口。 |
| `--interval` | `1.0` | 转录轮询间隔，单位为秒。 |
| `--refresh` | `3.0` | 网页兜底自动刷新间隔，单位为秒。 |
| `--stale` | `300` | 多少秒没有内容事件后将会话显示为 stale。 |
| `--webhook` | 无 | 将每个发出的事件 POST 到该 URL。 |
| `--claude-bin` | `claude` | Claude Code CLI 路径。 |
| `--claude-args` | 空 | 透传给 Claude 子进程的额外参数。 |
| `--msg-timeout` | `600` | 一次性消息的最长执行时间，单位为秒。 |
| `--permission-timeout` | `1800` | 托管审批等待秒数（默认 30 分钟），超时拒绝；`0` 表示无限等待。 |
| `--scan-subagents` | 关闭 | 启动时扫描全部子代理转录，而不是按需加载。 |

监控其他 Claude 配置目录：

```bash
CLAUDE_CONFIG_DIR=/path/to/.claude uv run monitor.py --host 127.0.0.1
```

## cc-switch 配置切换

项目内置原 [cc-switch](https://github.com/ciknight/cc-switch)（上游已归档，本地仓库已移除）的完整功能，数据仍保存在 `~/.cc-switch/`。可以在网页「配置」页管理凭据、profile、base 与全局/local 设置，也可以在终端使用 `cc-switch` 命令：

```bash
uv run cc-switch list
uv run cc-switch status
uv run cc-switch use <profile>           # 写入全局 ~/.claude/settings.json
uv run cc-switch local <profile>         # 写入当前项目 .claude/settings.local.json
uv run cc-switch env --print <profile>   # 脱敏预览，不启动
uv run cc-switch env <profile> [args...] # 用临时 settings 启动终端 claude
uv run cc-switch init | sync | add <name> | edit [profile|--base|--private] | remove <profile>
```

`use`/`local` 支持 `--apply-template` 以合并 `base.json` 的权限、Hooks 等其余设置；切换成功后会通知正在运行的看板标记受影响的存活托管进程。需要全局命令时可在仓库执行 `uv tool install -e .`（或固定版本 `uv tool install .`）；也可用 `uv run monitor.py cc-switch ...`。兼容边界、旧版设计文档和与旧 Node 实现的差异见 [`docs/cc-switch/`](docs/cc-switch/)。

## JSON API、SSE 与 webhook

网页看板只是服务的一个客户端。你也可以把同样的实时数据用于脚本、通知工具或自己的界面。

| 接口 | 用途 |
| --- | --- |
| `GET /sessions` | 获取会话概览；`?full=1` 返回详情，`?include_subagents=1` 加载子代理。 |
| `GET /sessions/<id>` | 获取单个会话，包括任务、子代理、待处理交互、托管状态，以及正在执行的命令的实时输出（`live_outputs`）。 |
| `GET /sessions/<id>/messages` | 分页读取对话消息（`limit`、`before`、`from`）。 |
| `GET /events` | 订阅 SSE 事件流；`?session=<id>` 只接收单个会话。 |
| `GET /interactions` | 获取待处理的权限和提问交互。 |
| `POST /sessions/<id>/message` | 使用 `{"text":"..."}` 发送或排队一条消息，可附带 `images`。 |
| `POST /new` | 在项目目录中创建新的一次性会话。 |
| `POST /hosted` | 创建或恢复常驻托管会话；同一会话启动中再次请求返回 409。 |
| `GET /hosted/list` | 托管进程 JSON 列表，包括最近退出的进程；`GET /hosted` 是网页。 |
| `GET /usage/stats` | 按天、模型、项目汇总；`warning` 表示历史不可用或旧汇总无法精确对账。 |
| `GET /file?path=…&download=1` | 下载完整的原始字节，不受文本预览截断限制。 |
| `GET /sessions/<id>/jobs` | 查看执行中、排队中和最近结束的任务。 |
| `POST /sessions/<id>/interrupt` | 中断当前托管回合并清空排队消息。 |
| `POST /sessions/<id>/approval` | 设置 `ask`、`auto`、`full`、`plan` 或 `acceptEdits` 审批模式。 |
| `POST /sessions/<id>/resume` | 重新托管没跑完的托管回合并发送续跑提示（同会话 5 分钟内最多 3 次）。 |
| `POST /sessions/<id>/dismiss-interrupted` | 忽略会话的"没跑完的托管回合"标记。 |
| `POST /sessions/<id>/effort` | 设置托管思考档位：`low`、`medium`、`high`、`xhigh`、`max` 或 `default`。 |
| `GET /jobs/<id>` | 查询发消息任务。 |
| `GET /healthz` | 轮询线程存活状态与最近一次成功扫描时间。 |
| `GET /projects/starred` | 读取项目星标（含 `revision`）；`POST` `{"cwd":"...","starred":true}` 切换。 |
| `GET /system` | 获取宿主机 CPU、内存、定时睡眠、推迟睡眠和残留进程状态。 |

客户端可在 `/message` 传 `expected_hosted_id` 指定托管进程，传 `null` 要求一次性执行；不传沿用自动路由。模式不符会返回 409，不会切换执行方式。审批偏好损坏时须先修复文件并重启，再恢复托管。续跑和忽略可带 `started_at` 核对中断记录；历史回填期间不允许续跑。

消息接口的 `generation` 变化时应重取最近页。`reconcile` 可传以逗号分隔的工具 ID（最多 100 个），从 `updates` 获取已合并的工具结果，即使消息总数没有增加。

网页发送框支持选择或粘贴 PNG、JPEG、GIF、WebP 图片，新建、一次性和托管消息均可只发图片。
API 通过 `images: [{"media_type":"image/png","data":"<纯 base64>"}]` 附件；每次最多 8 张，
单张原始数据不超过 3.75 MiB，总计不超过 20 MiB。

例如：

```bash
curl http://127.0.0.1:8765/sessions
curl -N http://127.0.0.1:8765/events
```

## 工作原理

```text
~/.claude/projects/*/*.jsonl
              │
              ▼
        增量轮询 + 扫描缓存
              │
              ▼
         monitor.py ───────────► JSON API / SSE / webhook
              │
              ▼
          响应式网页看板
              │
              ├──► claude -p --resume      （一次性消息）
              └──► 常驻 stream-json 进程   （托管会话）
```

Claude Sessions 读取 Claude Code 已经写入的转录文件。它维护每个文件的读取 offset，能够拼接不完整的行，通过校验扫描状态实现重启后的快速恢复，并且只在请求时解析对话消息。子代理转录默认按需加载。

监控流程不会改写你的转录。会话整理信息和网页偏好单独保存在 `<claude_dir>/claude-sessions/` 下。

## 开发

安装依赖并启动服务：

```bash
uv sync
uv run monitor.py --host 127.0.0.1
```

运行测试：

```bash
# Python
PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v

# 前端控件
node --test tests/test_frontend_controls.js
```

在 Windows PowerShell 中，先为 Python 测试命令设置 `PYTHONPATH`：

```powershell
$env:PYTHONPATH = '.'
uv run python -m unittest discover -s tests -p 'test_*.py' -v
```

项目刻意保持轻量：Python 标准库 HTTP 服务、Jinja2 模板、psutil 系统采样，以及自包含的 JavaScript 前端。

后端按 `claude_sessions` 包组织：`core`（扫描、任务、事件）、`hosted`（常驻 Claude 进程）、`session` 与 `transcript`（会话状态与消息解析）、`http_api`（REST/SSE），以及 `interactions`、`system`、`orphans`、`commands`、`util`、`config`、`hook`、`app` 等模块。根目录 `monitor.py` 仍是入口，同时作为兼容层重新导出公共符号。

双语文档网站位于 [`docs/`](docs/)。当 `main` 分支上的站点文件发生变化时，[`.github/workflows/pages.yml`](.github/workflows/pages.yml) 会自动部署到 [GitHub Pages](https://ciknight.github.io/cc-session/zh-CN.html)。本地预览可以直接打开 `docs/index.html`，或使用任意静态 HTTP 服务托管该目录。

## 贡献

欢迎提交 issue、bug 报告、文档改进和 pull request。

1. 较大的改动请先创建 issue，以便讨论方案。
2. 保持改动聚焦，并维持项目轻量、本地优先的设计。
3. 运行相关的 Python 和前端测试。
4. 用户可见行为发生变化时，请同步更新中英文 README。

## 许可证

Claude Sessions 采用 [MIT 许可证](LICENSE)。在遵守许可证条款的前提下，你可以自由使用、修改和分发本项目。

## 安全说明

- 服务**没有身份认证，也没有多用户隔离**。只能在可信机器或私有网络中运行。
- 推荐使用 `--host 127.0.0.1`；默认的 `0.0.0.0` 会监听所有网卡。
- 远程发消息会以你的本地权限和环境执行 Claude。
- 托管 **`full`** 模式会自动批准权限请求；需要人工审查时请使用 **`ask`**。
- 系统面板可以让宿主机睡眠或重启。浏览器确认提示不是安全边界。
- 如果要通过反向代理对外开放，必须自行添加适当的身份认证、授权、传输加密和请求防护。

---

Claude Sessions 是独立的社区项目，与 Anthropic 无隶属关系，也未获得其背书。

如果它让你的 Claude Code 工作流更轻松，欢迎为仓库点星并分享给更多人。
