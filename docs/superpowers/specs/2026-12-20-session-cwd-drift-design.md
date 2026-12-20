# 会话 cwd 漂移锚定设计

日期：2026-12-20

## 背景与目标

Claude Code 的 Bash / PowerShell 工具会在工作区内持久化 `cd`：命令切到项目子目录
后，转录里后续行的 `cwd` 与 `Primary working directory` 都会变成子目录（实测
`F:\code\dy` 执行 `cd F:/code/dy/videos/.cache/hot-topics && ...` 后，转录第 83 行
起 `cwd` 变成该缓存目录）。monitor 的 `handle_line` 无条件用每行 `cwd` 覆盖
`sess.cwd`，导致：

- 会话页按 `d.cwd` 请求 `/cc-switch?cwd=` 读取 `.claude/settings.local.json` 时读到
  子目录，拿不到项目根配置；
- 网页发消息、托管、续跑以漂移后的 cwd 启动 CLI，加载不到项目配置；
- 项目分组与星标跟着偏到子目录。

目标：

- 即便代理在项目内切换目录，会话仍以项目目录作为 cwd 展示、查配置与启动 CLI；
- 已经漂移的缓存会话在扫描时自动纠回，不改写原始转录；
- 真实项目迁移（旧目录不存在、换到新目录）维持现有行为。

**非目标**

- 不修改 Claude Code 的 Bash / PowerShell 行为，不加 hook；
- 不阻止代理在单条命令里切目录，只保证会话 cwd 不跟着漂移；
- 不修改转录文件内容。

## 方案

采用「monitor 侧锚定」：

1. **忽略向子目录的漂移**：`handle_line` 遇到与 `sess.cwd` 不同的 `cwd` 时，若新路径
   落在当前 `sess.cwd` 之内（`path_is_within`，规范化路径后判断），保留原 cwd；
   否则照旧更新（兼容项目迁移、真正换目录）。
2. **修复既有漂移**：`_apply_cwd_migrations` 开头增加修复步骤。对 `sess.cwd` 与转录
   所属项目存储目录名（`projects/<slug>`）不一致的会话，从当前 cwd 向上找 slug 与
   存储目录名相同、且存在的祖先目录；找到就把 `sess.cwd` 设为该祖先。子代理转录
   同样按父项目存储目录判断。修复后更新秘钥归属并标缓存脏。
3. **统一出口**：`sess.cwd` 即对外投影、`/cc-switch` 查询与各类启动（`/message`、
   `/hosted`、续跑、队列）使用的项目 cwd。下次从网页或托管恢复时 CLI 在项目根启动，
   新写入的转录行也会回到正确 cwd。

**边界**

- 当前 cwd 已是项目存储目录对应路径时不处理；
- 旧项目目录已不存在（真实迁移）时向上找不到匹配祖先，交给现有迁移逻辑；
- 原项目根与转录存储目录名对不上且不是子目录关系时保持原样。