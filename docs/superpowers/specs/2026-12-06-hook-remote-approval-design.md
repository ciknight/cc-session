# 终端会话远程审批（PermissionRequest hook）设计

第 7 批，也是 t3code 借鉴系列的最后一批。状态：**设计待确认**，未写产品代码。

## 1. 要解决的问题

在终端里开的 Claude Code 会话，遇到权限确认（执行命令、改文件、规划模式的计划审批）时，人必须回到那个终端才能处理。
本批让这类请求同时出现在网页看板上，可以在网页（包括手机）上允许或拒绝；终端里的弹窗不受影响，**哪边先处理哪边生效**。

## 2. 实测依据（2026-12-06，CLI 2.1.336，本机）

hook 只写在本次启动的内联 `--settings` 或临时设置文件里，没有改用户的全局设置。

| 问题 | 结论 | 怎么测的 |
|---|---|---|
| hook 等待期间终端弹窗是否可用 | **可用**。终端 +97.9 秒出现"Ready to code?"计划审批弹窗，+98 秒 hook 开始等待，8 秒后弹窗仍在；+107 秒在终端里批准，回合随即继续 | 伪终端里跑交互式 `claude` |
| 终端先作答后 hook 进程怎样 | **不会被杀**，等满设定秒数后照常输出，迟到的输出被忽略，终端无报错 | 同上；SDK 模式下宿主先批准也一样 |
| hook 代答在终端里是否生效 | **生效**。两次运行中终端弹窗挂着没人理，hook 到点给出 allow，计划被批准、模式切回 manual、回合跑到 DONE | 伪终端 |
| 并发语义 | 与宿主**并行，先决定者生效**；hook 先决定时提示工具一方收到 `control_cancel_request` | SDK 模式双向各测一次 |
| hook 不给决定 | 宿主 / 终端的作答照常生效 | SDK 模式 |
| 输入载荷 | 顶层字段 `cwd, effort, hook_event_name, permission_mode, prompt_id, session_id, tool_input, tool_name, transcript_path`；**没有 `tool_use_id`**；`permission_suggestions` 在四次观测里都不存在（规划审批、Write、Bash） | hook 把收到的内容写进日志 |
| 输出格式 | `{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{...}}}`；退出码 2 不算决定；**`ExitPlanMode`（以及文档里的 `AskUserQuestion`）的 allow 必须带 `updatedInput`**，不带就静默不生效 | SDK 模式：不带时请求一直挂着，带回显后 8 秒生效 |
| 超时 | 官方文档：command hook 默认 600 秒，可逐条配置；超时即取消、不给决定，权限流程照常走 | 文档，未实测 |
| 生效前提 | 交互式会话要先接受"工作区信任"弹窗，设置文件里的 hook 才运行；设置文件被直接修改后通常由文件监视器自动生效 | 第一次运行时观察到信任弹窗；后半句来自文档 |

## 3. 范围

做：
- 终端会话（非本服务拉起的进程）的工具权限请求，出现在网页上，可允许一次 / 拒绝。
- 显式开启、显式关闭；开启时修改用户的 `~/.claude/settings.json`，关闭时只撤掉自己那一条。
- 用户先在终端里处理了，网页上的卡片及时消失。

不做（保持轻量）：
- "始终允许 / 不再询问"按钮：本机没观察到 `permission_suggestions`，没有可实测的输入。卡片沿用现有的"有建议才显示"规则，服务端把建议原样回传，但不专门做界面。
- 网页上"拒绝并中断回合"：与托管卡片保持一致，拒绝只是把拒绝理由回给模型。
- 终端里 `AskUserQuestion` 的选择界面：它在交互模式下走终端自己的界面，不是权限请求。
- HTTP 类型的 hook（不起子进程）：没在本机验证过，令牌也得改成固定的，留作以后的事。

**先说明价值边界**：你的全局默认权限模式是 `bypassPermissions`，终端会话几乎不会弹权限。真正用得上的是规划模式的计划审批，以及用 `--permission-mode default`（或询问规则）开的会话。如果这不是你想要的使用场景，这一批可以不做。

## 4. 方案

### 4.1 开启 / 关闭

- 状态与运行配置合在一个文件：`CLAUDE_DIR/claude-sessions/hook-config.json`，内容
  `{"version": 1, "enabled": bool, "port": N, "token": "<hex>"}`。服务每次启动都按当前端口和新令牌重写它（`enabled` 沿用上一次的值），所以换端口、重启都不用重新开启。
- 接口：`GET /hook-approval` 返回 `{enabled, registered, port, error}`；`POST /hook-approval`（必须 JSON）body `{"enabled": bool}`，返回同样的状态。
- 开启时在 `~/.claude/settings.json` 的 `hooks.PermissionRequest` 下追加**一条**：

```json
{"type": "command",
 "command": "<服务进程的 python，正斜杠>",
 "args": ["<仓库根>/monitor.py", "hook", "--config", "<CLAUDE_DIR>/claude-sessions/hook-config.json",
          "--event", "PermissionRequest"],
 "timeout": <permission_timeout + 60，为 0 时 86400>}
```

  用 exec 形式（`command` + `args`）：不经过 shell，Windows 上不依赖 Git Bash，路径里的空格也不用转义。
- 关闭时只删这一条（按 `args` 里的 `--config <我们的配置文件路径>` 认），它所在的分组、事件、`hooks` 键变空时一并删掉，别的内容原样保留。
- 写文件前先备份到 `CLAUDE_DIR/claude-sessions/settings.json.bak`，再临时文件 + 替换。读不出来（不是标准 JSON）就拒绝并给出可以手工粘贴的那一段，绝不强行写。
- 重复开启不产生重复条目。`registered` 表示设置文件里现在确实有这一条（用户手工删掉后这里是 false）。
- 网页入口放在「系统」浮层：一行开关「终端会话远程审批」，点击时 `confirm` 写明会改哪个文件、加什么、备份在哪；失败回滚并把原因写进 `#err`。

### 4.2 hook 客户端（`claude_sessions/hook.py`）

- 现有客户端只认 `--port/--token`。新增 `--config <文件>`：读出端口和令牌；文件不存在、不是 JSON、`enabled` 为假，直接输出 `{}`。
- 环境里有 `CLAUDE_SESSIONS_MANAGED=1` 时直接输出 `{}`。`util.child_env` 给本服务拉起的所有命令行进程带上这个变量（hook 继承命令行的环境），托管会话和一次性消息的权限请求仍只走原来的 stdio / 自动放行路径，不会多出一张卡。
- 其余不变：回环 + 令牌、绕过代理、服务不可达时输出 `{}`（终端表现与没装 hook 一样）。

### 4.3 服务端 `POST /hook/PermissionRequest`

沿用 AskUserQuestion 那条路径的骨架（回环 + 令牌校验、登记 `Interaction`、等事件、回 JSON），差别在：

1. **跳过自己人**：`session_id` 是本服务托管的会话，直接回 `{}`。
2. **登记会话**：会话还没被轮询扫到时，用载荷里的 `transcript_path` 立即扫一次，让卡片有地方挂。
3. **交互对象**：`Interaction(..., session_id=sid, source="hook")`，`kind` 按现有规则是 `plan` 或 `permission`，预览、卡片、通知全部复用。
4. **等待的结束方式**（四种）：
   - 网页允许一次 → `decision: {"behavior": "allow", "updatedInput": <收到的 tool_input>}`（规划审批必须带）。
   - 网页拒绝 → `decision: {"behavior": "deny", "message": <理由或默认文案>}`。
   - 网页"始终允许"（仅当请求带 `permission_suggestions`）→ allow + `updatedPermissions: <建议>`。
   - 超时（`--permission-timeout`）或"已在终端处理" → `{}`。**不自动拒绝**：没人管网页时，终端里的弹窗该怎样就怎样。

### 4.4 "已在终端处理"的识别

hook 载荷没有 `tool_use_id`，只能靠转录判断。一个后台线程每秒看一遍待处理的 hook 审批：

- **绑定**：创建时（或之后 30 秒内）会话的活动心跳是「执行 <同名工具>」就记下它的 `since`。
- **心跳变了就算结束**：工具拿到结果（被批准后执行完，或被拒绝）时心跳会变成「等待模型响应」。这是"终端里批准 / 拒绝了"最直接的信号，卡片在命令开始跑之后就会消失，而不是等整个回合结束。
- **兜底**：请求之后回合正常收尾过（`max(last_turn_end_ts, last_end_turn_ts) >= 创建时间`），或者转录文件没了。
- 认不出来就不动，最迟超时。子代理里的权限请求会落在父会话页上、可以处理，但心跳对不上，只能靠兜底或超时。

判定为已处理时：`interaction_resolved`（`state: "gone"`）→ 卡片消失、等着的 hook 拿到 `{}` 退出。

### 4.5 网页

- 卡片：来源是 hook 且不是问答卡时，标题从「需要审批」改成「终端会话请求审批」，下面加一行小字「也可以直接在那个终端里处理」。按钮不变。
- 其余（待审批徽章、`/pending` 页、站内提示与浏览器通知）走现有逻辑。

## 5. 时序

```
终端会话请求权限 ──► 命令行同时做两件事
     ├─ 终端里弹出确认框（照常可用）
     └─ 启动 hook ──► POST /hook/PermissionRequest ──► 服务登记卡片、发 interaction_pending
                          │                                  网页显示卡片
              谁先处理谁生效：
              · 网页点允许/拒绝 ──► 服务回 JSON ──► hook 输出决定 ──► 命令行采用，终端弹窗关闭
              · 终端里处理 ──► 命令行采用；转录出现结果 ──► 心跳变化 ──► 卡片消失 ──► hook 拿到 {} 退出
              · 都不管 ──► 到 permission_timeout：卡片消失、hook 退出；终端弹窗仍在
```

## 6. 失败模式

| 情况 | 表现 |
|---|---|
| 服务没在跑 / 端口不对 | hook 连不上，输出 `{}`，终端与没装 hook 一样 |
| 服务卡住不回 | hook 一直等到自己超时（`permission_timeout + 60`）；终端弹窗照常可用 |
| 用户手工改坏了 `settings.json` | 开关接口拒绝、不写文件，返回可手工粘贴的内容 |
| python / 仓库路径变了 | `registered` 仍是 true 但 hook 起不来；终端多一条 hook 报错、弹窗照常；重新开关一次即可 |
| 两个服务实例共用一个 `CLAUDE_DIR` | 后启动的覆盖 `hook-config.json`，请求都送到它那里 |
| 没人处理的请求堆积 | 每个挂着的请求占一个小 python 进程，超时后退出 |

## 7. 安全

- `/hook/*` 仍然只接受回环地址 + 令牌；令牌每次启动重新生成，放在用户目录下的状态文件里。
- 改 `settings.json` 只在用户点了开关并确认之后；备份 + 原子写 + 只增删自己那一条。
- 网页接口依旧无鉴权，不要暴露到不可信网络（与现状相同）。

## 8. 测试与验收

- 单元：设置文件的增删（保留无关 hook、分组与键变空时清理、重复开启不重复、坏 JSON 拒写、备份存在）；`hook-config.json` 的读写；`/hook-approval` 的读写与 JSON 校验；`/hook/PermissionRequest` 的令牌、托管跳过、允许（带 `updatedInput`）、拒绝、超时回 `{}`、三种"已处理"判定、建议回传；hook 客户端的配置解析与托管绕过。
- 前端：卡片标题与小字；开关的确认、请求、失败回滚。
- 真实冒烟（会调用模型，`CLAUDE_SESSIONS_SMOKE=1` 才跑；hook 写在临时设置文件里，不碰用户的全局设置）：网页允许后工具执行；终端先处理后卡片消失。
- 真实终端复核：开关开启后在伪终端里跑一轮，网页上批准。

## 9. 没验证过的

- HTTP 类型 hook、`permission_suggestions` 的真实样子、"始终允许"端到端。
- 修改 `settings.json` 后已开着的终端会话是否立即生效（文档说会，没测）。
- hook 超时的实际表现（文档结论）。
- macOS / Linux 上的 exec 形式（本机只有 Windows）。

## 10. 涉及文件

`claude_sessions/hook.py`、`hook_approval.py`（新：设置合并、配置文件、开关）、`core.py`（`/hook/PermissionRequest` 的登记与等待、识别线程）、`http_api.py`（两个接口、`/system` 带状态）、`interactions.py`（`source`、`gone`）、`util.py`（`CLAUDE_SESSIONS_MANAGED`）、`templates/index.html`、`app.py`（启动时重写配置、启动识别线程）、测试、`CLAUDE.md` 与 README。
