# 会话 cwd 漂移锚定 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 代理在项目内 `cd` 到子目录时，会话 cwd 仍锚定在项目目录；已有漂移缓存自动纠回。

**Architecture:** `handle_line` 忽略落在当前 `sess.cwd` 之内的新 cwd；`_apply_cwd_migrations` 开头按转录所属项目存储目录名把已漂移的 cwd 还原到对应祖先目录。

**Tech Stack:** Python 标准库、unittest；`claude_sessions/core.py`、`claude_sessions/util.py`。

**Spec:** `docs/superpowers/specs/2026-12-20-session-cwd-drift-design.md`

## Global Constraints

- 不修改转录文件内容，不引入新依赖。
- 可替换依赖约定不变；测试用 `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`。
- 只处理项目内子目录漂移；旧目录已不存在的真实迁移继续走现有 `_apply_cwd_migrations` 逻辑。

## Review Focus

- `F:/code/dy/../dy2` 之类的非子目录路径不能被 `path_is_within` 误判为在 `F:/code/dy` 内。
- 已存在扫描缓存里 `cwd` 已是子目录的会话，在没有新写入行时也要在扫描后纠回。
- 项目根目录不存在时不要凭空锚定。
- 子代理转录的 cwd 漂移同样按父项目存储目录修复，但不改动父会话的秘钥归属。

---

### Task 1: 路径包含判断规范化 + 忽略向子目录的 cwd 漂移

**Files:**
- Modify: `claude_sessions/util.py` (`path_is_within`)
- Modify: `claude_sessions/core.py` (`Monitor.handle_line`)
- Test: `tests/test_scan_cache.py`

**Interfaces:**
- Consumes: `util.path_is_within(path, root) -> bool`
- Produces: `handle_line` 遇到落在当前 `sess.cwd` 之内的新 `cwd` 时保留 `sess.cwd`

- [x] **Step 1: Write the failing test**

```python
def test_subdir_cwd_drift_keeps_project_cwd(self):
    root = self.root / "proj"
    sub = root / "videos" / ".cache" / "hot-topics"
    sub.mkdir(parents=True)
    folder = (self.root / "config" / "projects"
              / re.sub(r"[^A-Za-z0-9]", "-", str(root)))
    folder.mkdir(parents=True)
    path = folder / "drift.jsonl"
    path.write_text(
        json.dumps({**self.user_line("a"), "cwd": str(root)}) + "\n" +
        json.dumps({**self.user_line("b"), "cwd": str(sub)}) + "\n",
        encoding="utf-8")
    mon = monitor.Monitor(600)
    mon.scan_once()
    sess = mon.by_sid("drift")
    self.assertEqual(sess.cwd, str(root))
    self.assertEqual(sess.summary(600)["project"], str(root))
```

- [x] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -k subdir_cwd_drift -v`
Expected: FAIL，`sess.cwd` 为子目录路径。

- [x] **Step 3: Implement**

`util.path_is_within` 先对两侧做 `os.path.normcase(os.path.normpath(...))`；
`handle_line` 在更新 `sess.cwd` 前，若已有 `sess.cwd` 且 `util.path_is_within(obj["cwd"], sess.cwd)`
为真则跳过更新；否则保持原有更新与秘钥归属逻辑。

- [x] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -k subdir_cwd_drift -v`
Expected: PASS。

- [x] **Step 5: Commit**（未提交：按约定等用户明确要求）

### Task 2: 修复已漂移的缓存会话

**Files:**
- Modify: `claude_sessions/core.py` (`Monitor._apply_cwd_migrations` 及辅助方法)
- Test: `tests/test_scan_cache.py`

**Interfaces:**
- Consumes: `Monitor._project_storage_dir(path)`、`util.claude_project_slug(cwd)`
- Produces: `_repair_drifted_cwd()`，在 `_apply_cwd_migrations()` 开头调用

- [x] **Step 1: Write the failing tests**

1. 首行 cwd 已是子目录（模拟旧缓存/漂移历史）时，扫描后 `sess.cwd` 回到与项目存储目录名匹配的祖先目录。
2. 项目根目录不存在时不修改 cwd。
3. 非子目录的真实 cwd 变化（如换到另一个已存在目录）仍被接受。

- [x] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -v`
Expected: 新测试失败。

- [x] **Step 3: Implement `_repair_drifted_cwd` 与祖先查找**

从 `sess.cwd` 的父目录逐级向上，找到 `util.claude_project_slug(str(parent)) == folder`
且 `parent.is_dir()` 的最近祖先；仅当当前 cwd 自身 slug 与 folder 不同才处理。更新时持
`self.lock`、核对会话与 cwd 未变，非子代理调用 `_assign_waiting_secret_paths_locked`，
变化后 `self.cache_dirty = True`。在 `_apply_cwd_migrations()` 开头调用。

- [x] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -v`
Expected: PASS。

- [x] **Step 5: Run full unit tests**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`
Expected: 全部通过。

- [x] **Step 6: Commit**（未提交：按约定等用户明确要求）

## 完成记录

- 新增 7 个测试（`tests/test_scan_cache.py` 6 个、`tests/test_util.py` 1 个），全部通过。
- 完整单元测试：823 tests OK（最终代码）。
- 未修改前端与转录；未执行 git commit。

## 审查修复

- Windows 上项目存储目录名 slug 比较改用 `util.project_slug_matches`（`normcase` 大小写不敏感），覆盖 `_cwd_anchor` 与既有迁移判断；补小写盘符目录名测试。
- `resume_interrupted` 对旧 `turn_ledger` 记录里的 cwd 走 `_cwd_anchor`，续跑也锚定到项目根；补回归测试。
- `handle_line` 与 `_cwd_anchor` 跳过 worktree 路径（`util.project_root(cwd) != cwd`），保留进入 worktree 的合法切换；补回归测试。
- 完整单元测试：826 tests OK。
