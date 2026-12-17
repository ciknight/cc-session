# 默认值标注与指令频率排序设计

日期：2026-12-17

## 背景与目标

1. 对话页的模型选择与思考档位默认都显示「默认」，看不出实际生效的是哪个模型 / 档位。
2. `/` 指令提示面板按目录原始顺序排列，常用命令不会浮到前面。

目标：

- 默认选项后面括号显示实际生效的模型 / 思考档位，方便确认当前模型。
- `/` 提示按使用频率从高到低排序，次数相同保持原顺序。

**非目标**

- 不改变默认值的语义与选择逻辑，只改展示。
- 不改服务端指令目录（内置命令仍来自托管进程 init）。
- 不做频率排行榜 UI、清理入口或跨浏览器同步。

## 方案

### 默认值来源

1. 只调一次 `get_settings`（采用）：CLI 已有控制请求，返回 `applied.model` /
   `applied.effort`；实测本机 CLI 可用。
2. 只用现有字段：会话最近回复的模型、`--claude-args` 的 `--model/--effort`；简单，
   但托管进程未发过回复时拿不到默认模型，未托管/新建会话也拿不到默认档位。
3. 自己维护模型 → 默认档位映射：会随 CLI 版本漂移，不做。

采用方案 1，并用 init 帧的 `model` 与 `--claude-args` 兜底。

### 服务端

- `Hosted` 新增 `applied_model` / `applied_effort`（最近一次 `get_settings` 的
  `applied` 字段；不保存 `sources` 等可能含配置原文的内容）。
- initialize 成功后异步查询 `get_settings`（失败/不支持静默忽略，不阻塞首条消息）；
  在 `system/init` 到达、`set_model` / `set_effort` 成功后刷新。
- `Hosted._on_init` 捕获 init 帧的 `model`，作为进程实际模型的兜底（`applied_model`
  优先）。
- 会话详情新增 `default_model` / `default_effort`：
  - 当前未保存 Web 覆盖时优先托管进程观测值（`applied_model` / init model /
    `applied_effort`）；否则 `--claude-args` 的 `--model` / `--effort`；模型再退到
    会话最近回复的 `d.model`。都拿不到为 `null`。
  - 保留现有 `active_model` / `effort` 语义不变。
- 新建会话页通过 `/cc-switch` 响应的 `default_model` / `default_effort` 获取
  `--claude-args` 的值（拿不到为 `null`）。

### 前端

- 模型下拉「默认」选项：有 `default_model` 时显示 `默认（<模型 ID>）`，否则保留
  `默认（清除 Web 覆盖）`。会话详情刷新时更新该选项文字。
- 思考下拉「默认」选项：有 `default_effort` 时显示 `默认（<档位>）`；CLI 明确返回
  `effort: null` 时显示 `默认（模型默认）`；未知时保留 `默认`。
- 选中具体 profile / 自定义 ID / 档位时，选中项的显示不变。

### 指令使用频率

- localStorage `slash_cmd_freq`：JSON 对象，命令名（不含 `/`）→ 次数。
- 两条发送路径（新会话、会话页）在 HTTP 202 后再计数；文本首个 token 匹配
  `/^\/([^\s]+)/` 才计，补全、失败、取消不计数。
- `filterCommands` 过滤后按次数降序排列，次数相同或都为 0 时保持原顺序。
- 读写 localStorage 失败时按空表处理，不影响提示面板。