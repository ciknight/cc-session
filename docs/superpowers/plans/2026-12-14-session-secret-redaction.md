# 会话密钥检测与脱敏实施计划

> **后续调整：** 当前公开入口是项目列表「密钥检查」，不再提供下文早期方案中的 `secrets` 命令或 `--apply`。网页使用 `POST /projects/secret-scan`，只扫描所选项目已登记的主转录和其子代理，不再遍历所有项目目录定位归属；报告有资源上限，并明确区分部分完成。侧栏仅以运行期内存标志提示新增命中。报告打开的会话始终带精确项目键，同 SID 有歧义则拒绝，不退回全局会话选择。受限详情、消息及工具全文用独立快照读取，逐行复核实际正文的工作目录，并限制每份转录 32 MiB；同 inode 的跨项目追加、改写或复核失败时拒绝，不和普通会话共享消息缓存。网页收起或切换项目时保留原项目在途检查，不重复提交。写入门槛仍关闭。

> **给实施者：**按任务执行，使用 `superpowers:subagent-driven-development` 或 `superpowers:executing-plans`。步骤以 `- [ ]` 跟踪。按用户已保存的执行偏好，独立文件可并行实施，各自做定向验证，最后集中审查和回归，不逐任务派审查者。仅在用户要求时提交。

**目标：**新增记录发现密钥后，等会话真正退出且可以阻止并发写入，再自动清理磁盘上的新命中；旧记录只能按明确选择的项目扫描和清理。

**架构：**共用纯 JSON 检测器和受保护的 JSONL 改写器；服务在现有轮询里记新增命中，由独立工作线程在安全退出后处理；历史由本地子命令按项目定位、报告和显式写入。

**技术栈：**Python ≥ 3.9、现有 `psutil`、标准库 `unittest`、`sqlite3`、`ctypes`，不新增依赖。

**设计：**[2026-12-14-session-secret-redaction-design.md](../specs/2026-12-14-session-secret-redaction-design.md)

## 全局约束

- 不提供全量历史入口，不新增设置页，不用模型或外部服务扫描内容；第一版不加看板实时遮盖。
- 新增检测不另开文件，不扫描启动回填或改写重放，只覆盖服务本就在跟读的转录；自动写入只针对新发现的那一行及可改写的字段。
- 空闲、时间戳未变或没有登记都不等于退出。未能验证进程身份或取得写入保护，保持待处理；不退化为无保护自动写入。
- 报告只含会话、位置、规则、计数与固定原因。不输出原值、前后缀、正文、可复用指纹或异常原文。不通过 SSE/webhook 新增告警。默认不生成明文备份；临时文件也按敏感文件处理。
- 不改会话标识、工具标识、签名或不透明载荷，不尝试重建签名。不修改凭据配置源。协议恢复验证只用隔离测试目录和假值，不碰用户真实记录。

## 审查重点

| 易踩坑的输入或竞态 | 钉住行为的测试 |
| --- | --- |
| JSON 转义、带签名的思考段、图片与重复出现的同一值 | `test_textual_copies_are_redacted_without_editing_signed_or_binary_blocks`（任务 1） |
| 旧写入句柄仍活着、临界窗口打开新写入者、来源发生变化 | `test_ntfs_guard_rejects_existing_and_new_writers_through_replace`、`test_changed_source_never_commits`（任务 2） |
| 邻接前缀项目、归并 worktree、同一文件的归属元数据冲突 | `test_only_selected_project_payload_reaches_detector`（任务 3） |
| 外部进程 PID 复用、用户恢复已退出的会话、托管后代仍存活 | `test_exit_gate_rejects_missing_or_ambiguous_identity_and_live_writers`（任务 4） |
| 只改新命中后，旧消息缓存、工具结果引用或磁盘扫描缓存仍能读出被改内容 | `test_committed_rewrite_reloads_projections_and_offsets`（任务 5） |

## 文件分工与顺序

- `secret_rules.py`：规则、受支持内容路径、已知值读取；任务 1。
- `secret_rewrite.py`、`secret_write_guard.py`：流式改写和平台保护；任务 2。平台保护可与规则并行验证，组装接任务 1 的接口。
- `secret_cli.py`、`app.py`：项目归属、报告与 CLI；任务 3。
- `secret_pending.py`、`secret_processes.py`：新增命中与进程证据；任务 4。任务 3 和 4 的文件不重叠，可按本文接口并行，真实联测在两边完成后执行。
- `core.py`、`CLAUDE.md`：轮询接线、启动预约和缓存联动；任务 5，待任务 1–4 的接口就绪。
- 以下新增 Python 文件都在 `claude_sessions/`。定向命令在 repo 根目录运行；PowerShell 如果环境需要，先设 `$env:PYTHONPATH='.'`。

### 任务 1：检测规则与凭据源

**文件：**新增 `claude_sessions/secret_rules.py`、`tests/test_secret_rules.py`。

**接口：**`SecretRules(known_values: Iterable[str] = ())`；`SecretRules.inspect(record: dict) -> tuple[SecretHit, ...]`；`SecretRules.redact(record: dict, hits: Sequence[SecretHit]) -> dict`（不改入参）；`SecretHit` 仅含 `field: tuple`、`start: int`、`end: int`、`rule: str`、`editable: bool`；`load_known_values(settings_path: Optional[Path], cc_switch_db: Optional[Path]) -> tuple[str, ...]`。

- [ ] 先写规则测试：`test_textual_copies_are_redacted_without_editing_signed_or_binary_blocks` 断言同一合成 token 出现在正文、工具参数和工具结果的副本均被遮盖，工具 ID、签名和图片 data 不变，签名思考正文若命中只报不可改。`test_decoded_pem_and_placeholders_are_idempotent` 断言转义多行私钥整块变成 `<redacted-private-key>`，公钥和普通哈希不动，再扫不重复。`test_known_sources_only_read_explicit_fields_and_never_echo_values` 用临时 JSON/SQLite 验证未指定不打开、非 Claude provider 或同文件其他字段不加入、损坏配置的错误不含原文。
- [ ] 执行 `uv run python -m unittest discover -s tests -p test_secret_rules.py -v`；应因新接口不存在而失败。
- [ ] 实现 JSON 字符串路径白名单：会话正文与文本块、`tool_use.input` 的文本内容（不改键名或结构）、`tool_result` 字符串/文本块、`toolUseResult` 的 `stdout`/`stderr`/`file.content` 与 `structuredPatch` 的文本行、压缩摘要/命令正文。签名思考仅检测文本，签名、图片/base64 及其它不透明块跳过。对同一字段中的重叠匹配先取完整私钥，其次取最长命中；固定占位为 `<redacted-private-key>` 和 `<redacted-token>`。规则覆盖配对的 PEM/OpenSSH 私钥标记，以及有明确前缀与边界的 Anthropic、GitHub、GitLab token；不匹配任意高熵字符串，不连网验证。
- [ ] 凭据源只读：`settings.json` 的 `env` 及 cc-switch SQLite `providers` 的 Claude `settings_config.env`，仅取 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`；跳过空值和明显占位符，有效值按字面匹配。SQLite 使用 `mode=ro` 与固定查询，不输出原始解析错误。任何显式指定源不可读时，不执行改写。
- [ ] 重跑定向测试，全部通过。

### 任务 2：JSONL 改写与 Windows 并发门槛

**文件：**新增 `claude_sessions/secret_rewrite.py`、`claude_sessions/secret_write_guard.py`、`tests/test_secret_rewrite.py`、`tests/test_secret_write_guard.py`。

**接口：**`LineMark(offset: int, tag: bytes)`；`mark_line(offset: int, raw: bytes, key: bytes) -> LineMark`（含行结尾的整行，用进程内随机密钥计算 HMAC，只供内存比较）；`rewrite_file(path: Path, rules: SecretRules, *, selection: Optional[Mapping[int, LineMark]], mark_key: Optional[bytes], allow_write: Callable[[BinaryIO], bool], guard_factory: Callable = open_rewrite_guard) -> RewriteResult`（回调接收同一受保护源句柄，用于复核项目或进程；调用前后回到行首）；`RewriteResult.status` 为 `changed` / `unchanged` / `busy` / `stale` / `invalid` / `unsupported` / `failed`，并含规则计数（无原文）；`open_rewrite_guard(path: Path) -> ContextManager[RewriteGuard]`，`RewriteGuard` 提供 `source: BinaryIO`、`open_stage() -> BinaryIO`、`commit() -> None`。

- [ ] 先写 `test_changed_source_never_commits`，模拟命中行或文件身份变化、最终进程复核转忙，都断言原件逐字节不变且无临时残留；`test_selected_offsets_only_and_preserves_unmodified_bytes` 断言自动模式保留同文件旧命中、未改行、Unicode、CRLF，不能把无效 JSON 或截断尾行变成成功；加提交异常、硬链接、reparse point、非固定本地卷与不支持平台的拒写用例。
- [ ] 先写 Windows 实测 `test_ntfs_guard_rejects_existing_and_new_writers_through_replace`：合成 JSONL 和独立 Python 子进程做握手，先持有写句柄时无法取得保护；持保护后，子进程发起追加、在提交前后分别验证原对象和新对象不能被打开写入，解除后能追加。测试成功路径真的替换内容、文件身份改变，且无丢行。用事件/管道同步，不用靠时间猜测进程位置。
- [ ] 执行 `uv run python -m unittest discover -s tests -p 'test_secret_rewrite.py' -v` 与 `uv run python -m unittest discover -s tests -p 'test_secret_write_guard.py' -v`；应因新接口不存在而失败。
- [ ] 流式实现：在同一保护区内从已打开源句柄读取，严格解码 UTF-8，逐行验证 JSONL。选定行核对偏移与整行 HMAC，只在完全相符时用当前规则重算并改写；文件中任一选定行不匹配，整文件不提交。`selection=None` 仅用于手动全文件处理；`{}` 不等同于 `None`。未改行原样写出，保持换行；有有效 JSON 但末尾缺换行时不自动改写，手动同样报告为异常待查。输出从不在磁盘另存明文备份，临时文件以不宽于源文件的权限创建（其中仍可能有未修改的旧历史）；刷新并验证输出为可读取的 JSONL，再复核来源与进程，提交后或失败时清理临时文件。无改动不替换。
- [ ] Windows 写入保护先用任务内的小型真实锁测试验证：`CreateFileW` 对源文件请求读取并只共享读/删除，禁止既有或新开写句柄；同目录独占创建暂存文件，句柄具备写入/重命名权限且不共享写入，提交前确保其权限不扩大。保留源和暂存两个句柄，通过 `SetFileInformationByHandle(FileRenameInfoEx)` 的替换与 POSIX 重命名标志提交，直至提交完成才解除保护；同一转录的两个本项目写入者另用跨进程互斥串行。用句柄文件身份复核同一路径，拒绝多硬链接、越界链接与未经验证的卷，保护父路径不被改指。以固定本地 NTFS 为首版验证目标；非 Windows、其他卷或替换 API 不能通过真实测试时，保留只读报告，**不得**以先关保护句柄再 `os.replace` 的方式启用写入。普通读者造成分享冲突时可重试，不关闭写入保护去抢提交。
- [ ] 重跑两个定向套件；当前 Windows/本地 NTFS 的真实成功路径须通过，不能把跳过当成可启用写入的证据。实现依据：[CreateFileW](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)、[FILE_RENAME_INFORMATION](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntifs/ns-ntifs-_file_rename_information)。交叉参考 [Python 对句柄共享与原子改名的讨论](https://discuss.python.org/t/adding-atomicwrite-in-stdlib/11899/16) 和 [MoveFileExW 的共享限制](https://bugs.python.org/issue46003)，但启用门槛以目标平台实测为准。

### 任务 3：按项目扫描历史与显式清理

**文件：**新增 `claude_sessions/secret_cli.py`、`tests/test_secret_cli.py`；修改 `claude_sessions/app.py` 的入口分发。

**接口：**使用任务 1 的 `SecretRules`/`load_known_values`、任务 2 的 `rewrite_file`、任务 4 的 `probe_registered_writers`。`main(argv: Sequence[str]) -> int`；`iter_project_transcripts(claude_dir: Path, project: Path) -> Iterator[Path]`；`report_file(path: Path, rules: SecretRules) -> Iterator[Finding]`，`Finding` 仅含 `sid: str`、`line: int`（从 1 起）、`rule: str`、`count: int`、`editable: bool`。CLI：`uv run monitor.py secrets --project <项目绝对路径> [--apply] [--settings-json <路径>] [--cc-switch-db <路径>]`。退出码 `0` 完成、`1` 有无法处理或范围未确定的文件/错误、`2` 参数错误；只读模式发现密钥不是命令失败。

- [ ] 先写 `test_only_selected_project_payload_reaches_detector`：`repo` 与 `repo-other`、`repo/sub`、`repo/.claude/worktrees/w`、子代理、缺失和冲突 cwd、目录联接，并用 spy 确认邻项目正文从未进入检测器。`test_cli_never_applies_without_a_project_and_explicit_flag` 断言无项目、相对项目、`--all`、没有 `--apply` 均不调用改写。`test_apply_skips_live_session_and_unknown_probe` 断言父 PID 活着或探测读失败时不写，并检查 stdout/stderr 不含合成凭据和恶意换行。
- [ ] 执行 `uv run python -m unittest discover -s tests -p test_secret_cli.py -v`；应先失败于新接口缺失。
- [ ] 入口在原有 argparse 启动服务器前分发，不改 `hook` 与服务参数。项目选择只接受规范化绝对路径，按 `util.project_root` 与 `Monitor.project_map` 的最外层祖先规则比较完整路径组件；不从 Claude 的目录名反推 cwd。用路径条目已核验身份的扫描缓存 cwd，或每份主转录首尾各最多 256 KiB 的完整行内 cwd 元数据做候选定位；无可靠归属就跳过，不能用根目录或邻项目兜底。只枚举形如 `projects/<目录>/<sid>.jsonl` 及该主会话的 `subagents/agent-*.jsonl`，拒绝越界链接。进入检测前对候选转录完整预检 cwd（不调用密钥检测器），发现不在同一归并项目的 cwd 则剔除；子代理以已核验的父会话定范围，若有自己的冲突 cwd 也排除。归属预检后校验文件身份/大小/修改时间与实际检测快照一致；写入时在受保护的源句柄上复核。只读允许检查仍开着的会话；扫描期间发生变化则标为未完成，让用户重试。
- [ ] `--apply` 向用户明确要求关闭目标会话和写入进程后执行，按会话及父 SID 排除当前登记的写入者；探测失败与确定无登记须区分。用任务 2 的保护区与写入复核，不另写替换逻辑，不打印配置内容、捕获异常原文或未约束的 SID。写入前重新核对归属；标出部分成功和不能处理的文件。没有 `--apply` 不创建临时文件或修改缓存。
- [ ] 重跑定向测试，全部通过。

### 任务 4：待处理命中与可信退出证据

**文件：**新增 `claude_sessions/secret_pending.py`、`claude_sessions/secret_processes.py`、`tests/test_secret_pending.py`、`tests/test_secret_processes.py`。

**接口：**`PendingSecrets(limit_files: int = 128, limit_lines: int = 4096)`，含 `remember(path: Path, identity: tuple, writer_sid: str, mark: LineMark, counts: Mapping[str, int]) -> bool`、`mark_line(offset: int, raw: bytes) -> LineMark`、`snapshot() -> tuple[PendingFile, ...]`、`finish(entry: PendingFile, status: str) -> None`；`PendingFile` 含 `path`、`identity`、`writer_sid`、`marks`；`PendingSecrets.mark_key` 仅内存。`ExitEvidence.observe(sid: str, process: WriterProcess) -> None`、`ExitEvidence.state(sid: str) -> str`（`alive` / `exited` / `unknown`）；`WriterProcess` 表示已核实的进程实例，提供 `identity`（PID 与进程创建时间）、`state() -> str`、`close() -> None`；`hosted_writer(proc: subprocess.Popen) -> Optional[WriterProcess]`；`probe_registered_writers(claude_dir: Path, sid: str) -> WriterProbe`，`WriterProbe` 含 `reliable: bool` 与 `processes: tuple[WriterProcess, ...]`。只有 `reliable=True` 且 `processes` 为空才表示可靠无登记写入者。

- [ ] 先写 `test_exit_gate_rejects_missing_or_ambiguous_identity_and_live_writers`：始终无登记、读取出错、PID 复用、第二个登记仍存活、托管后代未确认的输入分别不得呈现可改写；真正观察过的孩子退出且无其他写入者才可通过。`test_pending_contains_no_plaintext_and_stale_marks_are_not_reapplied` 断言不重复登记同文件同一行、缓存不含原值、文件换代的不安全条目不按偏移重试、写入忙不会丢失待处理。`test_pending_is_bounded_and_finish_keeps_new_marks` 验证达到上限只作一次明确提示，以及并发追加的新条目不被旧快照的完成回调移除。
- [ ] 执行 `uv run python -m unittest discover -s tests -p 'test_secret_pending.py' -v` 与 `uv run python -m unittest discover -s tests -p 'test_secret_processes.py' -v`；应因新接口不存在而失败。
- [ ] 待处理仅驻留服务内存，不另建含凭据的台账；重启未写入的命中改由按项目手工复查。对每个文件记录身份和命中行验证信息，不存已脱敏副本或原值，HMAC 不落盘、不对外发布，超量提示但不盲目扩大范围；`busy` 延迟重试，`stale` / `invalid` / `unsupported` 转为本地待人工提示，不循环刷日志。完成只移除所认领的版本。
- [ ] 保留既有 `liveness.read_cli_sessions()` 的宽松语义供看板使用，不拿它的 False/缺席做退出证明。Windows 对已观察的外部登记核对 `pid` 和 `procStart`，保留 `OpenProcess` 的同步句柄及实际进程创建时间，用 `WaitForSingleObject(..., 0)` 的信号确认原进程实例退出；登记缺字段、身份不符、句柄打开失败或返回未知都不批准。探测要处理同 SID 的多个登记。服务托管直接以对应 `Popen.poll()` 的退出码和已确认的 SID 为证据，不用 `Hosted.alive()==False`。对子代理/已知后代不能确认写入者身份时保持待处理，不能只查父进程。全程不结束用户进程。
- [ ] 重跑两个定向套件，全部通过。

### 任务 5：接入轮询、缓存与隔离验收

**文件：**修改 `claude_sessions/core.py`、`CLAUDE.md`；新增 `tests/test_secret_monitor.py`。实际改动另含 `claude_sessions/config.py`、`claude_sessions/http_api.py`、`claude_sessions/usage.py`、`tests/test_scan_cache.py`、`tests/test_management_api.py`：发布门槛统一受保护；消息快照按实际打开的句柄确认身份；子代理用量从原子换代后重新跟读。扫描缓存条目由 `core.py` 追加身份字段，无需修改 `scan_cache.py` 或更改锁序。

**接口：**`Monitor._observe_secret_line(sess, record: dict, offset: int, raw: bytes) -> None`（只从现有扫描路径调用）；`Monitor._drain_secret_candidates() -> None`（工作线程入口）；`Monitor._reserve_secret_rewrite(sid: str) -> bool` 与 `Monitor._release_secret_rewrite(sid: str) -> None`。不新增 HTTP/API 或开关。

- [ ] 先写失败测试 `test_poll_does_not_report_replay_or_partial_lines`：回填含合成密钥但不报告，单独半行不进检测，补齐后只报一次，并检查没有额外转录读取。`test_poll_rewrites_only_new_hits_after_real_exit_and_exclusive_guard`：退出前和写入保护忙时原件不变；两关都过后只动新增命中。`test_resume_reservation_beats_background_write`：启动/一次性消息已预约时改写让路，持改写预约时不能开始对同一 SID 继续执行，失败后释放预约。`test_committed_rewrite_reloads_projections_and_offsets`：预热消息和扫描缓存后替换较早的文本；新窗口不返回旧值、旧工具结果 ref 返回 409、同会话追加正常、统计不重复。补一例服务不运行时 `--apply`，下次启动不信任旧磁盘缓存。
- [ ] 执行 `uv run python -m unittest discover -s tests -p test_secret_monitor.py -v`；应先失败于缺少接线。
- [ ] 在 `_scan_path_locked` 的完整行、字节边界、`replay_until` 和 `handle_line` 已解析对象处挂接，保持 `handle_line(sess, line)` 的现有用法；记录行起始偏移（原字节，不再次编码），复用本次 JSON 解析。不把首次回填、重写重放或懒加载历史重新检测。把脱敏异常转为固定本地提示，不进入转录解析的原文日志。仅在有待处理项时启动有界后台工作；活跃会话可报告但不立即写；慢文件不能占监控全局锁或阻塞 HTTP。
- [ ] 工作线程先在现有 `Monitor.lock` 下短暂预约 SID，与 `busy`、`starting_sids`、启动托管、续跑和发送入口互斥；再持每文件 `scan_lock`，复核队列文件身份与当前实测进程/子代理状态，调用任务 2 的写入保护；清理前再次核对预约及新写入者。任务 5 的守卫还要拒绝队列等待中的新托管身份。所有路径释放预约，不持 `Monitor.lock` 做文件 I/O。锁顺序仍为文件锁 → Monitor；不要持 Monitor 锁调用获取 Hosted 锁的代码。
- [ ] 成功原子替换令文件身份变化，复用现有文件重放、消息窗口换代和 `full_ref` 校验机制。磁盘扫描缓存的恢复须同时核对文件身份和尾样本；无文件身份的旧在线条目按原有静音路径重建一次，保留历史归档流程。落盘基线用它对应的旧身份，不能给旧摘要贴新文件身份；共享读辅助函数以实际句柄取身份，避免 stat 后开到另一代文件。若尚有基于旧偏移的后台用量重算，用现有 Session 身份校验丢弃旧结果。成功后触发该路径只读重建，不能把旧摘要/旧 offset 落为新一代缓存。没有改动时不换代。记录用户须知：清理前实时输出可能够得着原文，既有备份、已发事件及非转录文件不在本次范围。
- [ ] 集中验证：`uv run python -m unittest discover -s tests -p 'test_*.py' -v`、`node --test tests/test_frontend_controls.js`、`git diff --check`。在临时 `CLAUDE_CONFIG_DIR` 下用假 CLI 做一轮“命中 → 不退出不改 → 退出后改 → 按 SID 恢复再追加”。假 CLI 无法验证 CLI 自身恢复格式；用户另行授权后，才用真实 CLI 和假凭据做隔离的恢复冒烟并独立报告结果。Windows 实际写入保护未通过则不启用自动写入，文档写明可手动检查，不声称已验证真实恢复。最后对照实际实现更新计划偏差。

## 实施记录

- 历史定位只用首尾限量采样与候选全文归属核验，不读扫描缓存。CLI 只接受 UUID 主会话和十六进制子代理文件名作为可靠 ID；无法核实归属时报告跳过，不扩大范围。
- 自动处理复用轮询解析。Windows 用文件创建时间区分首轮中新建的转录和已存在的历史；没有可靠创建时间时，不把首次发现的存量视为新增。新记录由单个有界后台线程处理；未捕捉到活写入者、独立子代理或不能安全改写的签名内容待人工处理。待处理项不跨服务重启。
- 进程验证使用真实合成写入子进程在临时配置目录做「写入→退出→替换→同 SID 重新打开并追加」。真实 Claude CLI 恢复冒烟尚未运行，不把合成写入测试当成真实 CLI 的签名及上下文恢复验证。
- Windows NTFS 真机验证分别覆盖旧/新文件句柄、可写映射、目录重指、权限继承、重复改写与分享冲突。允许删除共享时目标名可能在最后复核后被换掉；禁用删除共享时 `FileRenameInfoEx`（包括相对于已固定目录的原生调用）因分享冲突拒绝替换。没有验证到按预期目标文件 ID 提交的原子方案，**发布门槛未通过**。`config.SECRET_TRANSCRIPT_WRITES` 保持 `False`，不是用户设置；两个写入入口都拒绝真实写入，写入流程仅在合成测试中启用。以后启用前还须处理进程采样之间不可见的写入者，不能用上一进程的退出凭证批准后来追加的批次。

## 展示打码阶段记录（2026-12-14）

- 「查历史」入口维持项目看板只读；本阶段把打码做在服务端出口，而不是浏览器遮罩：`secret_display`
  （`mask_text` / `mask_clip` / `StreamMask`）、`secret_browser`（SSE/recent 投影，webhook 保持原语义）、
  `util.api_error_fields`/`result_error_text` 的 `text_transform` 裁剪前钩子、审批/提问按序号作答、
  作业摘要/结果/错误与中断横幅的展示副本。
- 流式接入覆盖托管 `stream_text`、正文块、思考与工具参数预览、`Hosted.info` 快照，以及命令实时输出：
  跟读器改为按实际句柄核对身份/边界样本、按 `TICK_BYTES` 顺序追赶（不再跳读）、先解码去 ANSI 再打码、
  最后裁 `TAIL_CHARS`；事件带 `generation`/`revision`，前端按版本对账（较新但更短/为空的帧可覆盖旧值）。
- 前端不再渲染或逐字比对发送草稿：回显按提交身份/水位对账，失败只显示固定提示；Markdown 占位符按字面
  文本显示，含占位符的链接去掉；`sessionStorage` 折叠键已换稳定键并清旧键。
- 旧扫描缓存恢复时把展示字段再打码一遍；旧前端行为测试按新契约更新（不再显示草稿原文、命令名或
  `job.error/result` 原文）。通用文件旁路拒绝读取 `CLAUDE_DIR` 内部记录、命令输出根与标准
  `~/.cc-switch` 配置，普通项目文件不受影响。
- 审查后修复：通用文件预览同时拒绝标准 `~/.claude`（自定义配置目录时不再留旁路）；Markdown sentinel
  改用显式 `\uE000`/`\uE001`；占位常量复用 `secret_rules`；命令输出卡在 `generation` 变化时同步替换
  标题与白名单参数；`stream_part` 使用独立、严格递增的 `part_revision`；`last_api_retry` 的结构化
  错误递归打码；正文块索引复用时先收口旧块、映射清理只删自己。补别名打码、重试结构错误、预览块
  版本与索引复用四个回归测试。
- 验证：752 项 Python、254 项 Node 通过，`git diff --check` 通过。隔离 `CLAUDE_CONFIG_DIR` 下用合成
  转录起真实服务，实测列表/详情/消息/工具全文/SSE 快照均无原文、保留占位；`/view`、`/file`（含
  meta/download）、`/fs?trusted=1` 对转录返回 403，普通项目文件预览与转录字节不变。另用系统 Chrome
  （Playwright）打开列表与会话页，确认 DOM 无原文、占位符正常显示、全文链接返回打码文本、无页面脚本
  错误。`SECRET_TRANSCRIPT_WRITES` 保持 `False`，未开放原地替换，未重启用户现有服务。
