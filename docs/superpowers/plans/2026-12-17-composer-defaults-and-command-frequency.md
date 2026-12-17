# 默认值标注与指令频率排序 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 对话页模型/思考的「默认」选项括号显示实际生效值，`/` 指令提示按浏览器内使用频率排序。

**Architecture:** 托管进程通过 CLI 控制请求 `get_settings`（`applied.model` / `applied.effort`）与 `system/init` 的 `model` 获取实际默认值，会话详情和 `/cc-switch` 响应投影出 `default_model` / `default_effort`；前端据此更新下拉默认项文字。指令使用次数存在浏览器 `localStorage`，在 HTTP 202 后计数，过滤提示时按次数稳定排序。

**Tech Stack:** Python 标准库（unittest）、Jinja 单文件 SPA（原生 JS）、Node `node:test`。

**Spec:** `docs/superpowers/specs/2026-12-17-composer-defaults-and-command-frequency-design.md`

## Global Constraints

- 代码、注释与文档使用中文；技术标识符保持原样。
- 前端 `templates/index.html` 内联脚本不得出现连续两个左花括号（Jinja 语法冲突）。
- 不引入新依赖；不改变 `active_model` / `effort` 现有语义与默认值逻辑。
- `get_settings` 只保存 `applied.model` 与 `applied.effort`，不保存 `sources` 等配置原文。
- localStorage 读写失败按空表处理，不得影响提示面板与发送。
- 测试命令：`PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`；前端 `node --test tests/test_frontend_controls.js`。

## Review Focus

- 旧版 CLI 不回应或拒绝 `get_settings`、或进程退出时，首条消息不能被拖慢，托管继续工作（Task 2 测试）。
- 乱序到达的旧 `get_settings` 响应不能覆盖较新的模型/档位观测（Task 2 测试）。
- Web 已保存模型或档位覆盖时，「默认」括号不能把当前覆盖值误显示成默认值（Task 3 测试）。
- `get_settings` 响应里的 `sources` 可能含配置原文/凭据，不能进入 Hosted 状态、详情或日志（Task 2 测试）。
- localStorage 被禁用、损坏或写满时，`/` 提示仍按原顺序显示且发送不受影响；失败的发送不增加频率（Task 5 测试）。

---

### Task 1: `--claude-args` 的 `--effort` 解析

**Files:**
- Modify: `session_preferences.py`
- Test: `tests/test_session_preferences.py`

**Interfaces:**
- Consumes: 现有 `EFFORT_LEVELS`、`default_model(args)` 风格。
- Produces: `default_effort(args) -> str | None`，返回 `--effort` / `--effort=value` 中最后一个合法档位，非法值或无参数返回 `None`。

- [ ] **Step 1: Write the failing test**

在 `tests/test_session_preferences.py` 的模型参数测试附近新增：

```python
def test_default_effort_reads_last_valid_effort_argument(self):
    self.assertIsNone(prefs.default_effort([]))
    self.assertIsNone(prefs.default_effort(["--effort", "ultra", "--effort=max"]))
    self.assertEqual(prefs.default_effort(["--verbose", "--effort", "high"]), "high")
    self.assertEqual(prefs.default_effort(["--effort=low", "--effort=max"]), "max")
    self.assertIsNone(prefs.default_effort(["--effort=ultra"]))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_session_preferences.py' -v`
Expected: FAIL with `AttributeError: module 'session_preferences' has no attribute 'default_effort'`

- [ ] **Step 3: Implement `default_effort(args) -> str | None` in `session_preferences.py`**

与 `default_model` 同样的扫描方式（`--effort value` 与 `--effort=value`），返回值仅在 `EFFORT_LEVELS` 中时有效，否则 `None`。

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_session_preferences.py' -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add session_preferences.py tests/test_session_preferences.py
git commit -m "feat: 解析 --claude-args 的默认 effort"
```

---

### Task 2: Hosted 捕获 CLI 实际模型与思考档位

**Files:**
- Modify: `claude_sessions/hosted.py`
- Modify: `tests/fake_claude.py`
- Test: `tests/test_model_execution.py`

**Interfaces:**
- Consumes: 现有 `Hosted._control(subtype, timeout=None, **params)`、`EFFORT_LEVELS`、`_send_loop` 的 initialize 之后、`_on_init`、`set_effort`。
- Produces: `Hosted` 实例属性 `applied_model: str | None`、`applied_effort: str | None`、`applied_effort_known: bool`、`init_model: str | None`；方法 `refresh_applied_settings(timeout=5, _seq=None)` 与 `_schedule_settings_refresh()`。

- [ ] **Step 1: Extend `tests/fake_claude.py`**

- 解析 `--effort` / `--effort=value` 到 `effort`（默认 `"medium"`）。
- `system/init` 帧增加 `"model": model or "fake-default-model"`。
- `apply_flag_settings` 的 `settings` 含 `effortLevel` 时更新全局 `effort`（`None` 回落 `"medium"`，合法档位直接采用）。
- `control_request` 处理 `subtype == "get_settings"` 时返回：
  `{"effective": {}, "applied": {"model": model or "fake-default-model", "effort": effort}}`。

- [ ] **Step 2: Write failing tests in `tests/test_model_execution.py`**

1. `test_hosted_captures_applied_settings_and_init_model`：
   - `host, job_id, _ = self.start_host_capturing(resume_id="existing")`；`wait_done(job_id)`；
   - 轮询等待 `host.applied_model == "fake-default-model"`、`host.applied_effort_known is True`、`host.applied_effort == "medium"`、`host.init_model == "fake-default-model"`；
   - `set_effort("existing", "high")` 后等待 `host.applied_effort == "high"`。
2. `test_refresh_applied_settings_keeps_only_applied_and_rejects_stale`：
   - `host = hosted.Hosted(self.mon, str(self.root))`；
   - patch `host._control` 返回 `{"applied": {"model": "m1", "effort": "high"}, "sources": [{"settings": {"token": "secret-value"}}]}`；
   - `host.refresh_applied_settings()` 后断言 `applied_model == "m1"`、`applied_effort == "high"`、`applied_effort_known is True`，且 `"secret-value" not in repr(vars(host))`；
   - 设 `host._settings_seq = 2`，用 `_seq=1` 返回另一份 `applied` 调用 `refresh_applied_settings`，断言旧值未被覆盖。
3. `test_settings_refresh_failure_is_swallowed`：
   - patch `host._control` 抛 `TimeoutError("timeout")`；
   - 调用 `host._schedule_settings_refresh()` 后短暂等待，断言不抛异常、`host.applied_model is None`、`applied_effort_known is False`。

- [ ] **Step 3: Run tests to verify they fail**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_model_execution.py' -v`
Expected: FAIL（`Hosted` 没有 `applied_model` / `refresh_applied_settings`）

- [ ] **Step 4: Implement in `claude_sessions/hosted.py`**

- `__init__` 增加 `self.init_model = None`、`self.applied_model = None`、`self.applied_effort = None`、`self.applied_effort_known = False`、`self._settings_seq = 0`。
- `refresh_applied_settings(self, timeout=5, _seq=None)`：调用 `self._control("get_settings", timeout=timeout)`；在 `self.ready` 下若 `_seq is not None and _seq != self._settings_seq` 则丢弃；读取 `data["applied"]`（仅 dict），更新非空字符串 `model`，并在 `"effort" in applied` 时设置 `applied_effort`（合法档位或 `None`）与 `applied_effort_known = True`；忽略其余字段。
- `_schedule_settings_refresh(self)`：在 `self.lock` 下自增 `self._settings_seq` 取 `seq`，启动 daemon 线程调用 `refresh_applied_settings(_seq=seq)` 并吞掉 `(RuntimeError, TimeoutError, OSError, ValueError)`。
- 调用点：
  - `_send_loop` initialize 成功后 `_schedule_settings_refresh()`；
  - `_send_loop` `set_model` 成功后 `_schedule_settings_refresh()`；
  - `set_effort` 控制成功后 `_schedule_settings_refresh()`；
  - `_on_init` 在 `self.ready` 内：合法 `model` 字符串存 `self.init_model`；`init_obj` 含 `"effort"` 时更新 `applied_effort` / `applied_effort_known`；`ready` 块结束后调用 `_schedule_settings_refresh()`。

- [ ] **Step 5: Run tests to verify they pass**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_model_execution.py' -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add claude_sessions/hosted.py tests/fake_claude.py tests/test_model_execution.py
git commit -m "feat: 托管进程捕获 CLI 实际模型与思考档位"
```

---

### Task 3: 详情与 `/cc-switch` 投影默认值

**Files:**
- Modify: `claude_sessions/http_api.py`
- Test: `tests/test_api_projection.py`
- Test: `tests/test_management_api.py`

**Interfaces:**
- Consumes: Task 1 的 `default_effort(args)`、Task 2 的 `Hosted` 属性。
- Produces: `http_api.default_model_value(mon, sid, detail) -> str | None`、`http_api.default_effort_value(mon, sid) -> tuple[str | None, bool]`；`GET /sessions/<id>` 与单会话 SSE 快照的 detail 增加 `default_model`、`default_effort`、`default_effort_known`；`GET /cc-switch?cwd=` 响应增加 `default_model`、`default_effort`。

- [ ] **Step 1: Write failing tests**

在 `tests/test_api_projection.py` 新增（复用 `Preferences`，用 `SimpleNamespace` 代替 `efforts`/`claude_args`/`hosted_by_sid`）：

```python
def test_default_model_prefers_host_only_without_web_override(self):
    host = SimpleNamespace(alive=lambda: True, applied_model="applied",
                           init_model="init-model")
    mon = SimpleNamespace(hosted_by_sid={"s": host},
                          preferences=Preferences(None),
                          claude_args=["--model", "arg-model"])
    self.assertEqual(http_api.default_model_value(mon, "s", {"model": "recent"}), "applied")
    host.applied_model = None
    self.assertEqual(http_api.default_model_value(mon, "s", {"model": "recent"}), "init-model")
    mon.preferences = Preferences("selected")
    host.applied_model = "applied"
    self.assertEqual(http_api.default_model_value(mon, "s", {"model": "recent"}), "arg-model")
    mon.claude_args = []
    self.assertIsNone(http_api.default_model_value(mon, "s", {"model": "recent"}))
    mon.preferences = Preferences(None)
    self.assertEqual(http_api.default_model_value(mon, "s", {"model": "recent"}), "recent")

def test_default_effort_reports_known_null_and_unknown(self):
    host = SimpleNamespace(alive=lambda: True, applied_effort="high",
                           applied_effort_known=True)
    mon = SimpleNamespace(hosted_by_sid={"s": host},
                          efforts=Preferences(None), claude_args=[])
    self.assertEqual(http_api.default_effort_value(mon, "s"), ("high", True))
    host.applied_effort, host.applied_effort_known = None, True
    self.assertEqual(http_api.default_effort_value(mon, "s"), (None, True))
    mon.hosted_by_sid = {}
    self.assertEqual(http_api.default_effort_value(mon, "s"), (None, False))
    mon.claude_args = ["--effort=low"]
    self.assertEqual(http_api.default_effort_value(mon, "s"), ("low", True))
    mon.efforts = Preferences("max")
    self.assertEqual(http_api.default_effort_value(mon, "s"), ("low", True))
```

在 `tests/test_management_api.py`：

- 更新 `test_cc_switch_status_only_called_for_known_cwd`：设置 `self.mon.claude_args = ["--model", "arg-model", "--effort", "high"]`，断言响应 `default_model == "arg-model"`、`default_effort == "high"`。
- 新增 `test_session_detail_exposes_effective_defaults`：`self.mon.claude_args = ["--model", "arg-model", "--effort=high"]`；GET `/sessions/sid-1` 断言三个字段；再放一个真实 `hosted.Hosted(self.mon, str(self.project))`（设 `alive = lambda: True`、`process_model = None`、`applied_model = "hosted-model"`、`applied_effort = "low"`、`applied_effort_known = True`）到 `self.mon.hosted_by_sid["sid-1"]`，断言详情优先返回 `hosted-model` / `low`；保存模型偏好后（`self.mon.preferences.set("sid-1", "selected")` 并清空 `claude_args`）断言 `default_model is None`（不会把覆盖值当默认）；清空 `hosted_by_sid` 后断言 `default_effort is None`、`default_effort_known is False`。

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_api_projection.py' -v`
Expected: FAIL（`http_api.default_model_value` 不存在）

- [ ] **Step 3: Implement in `claude_sessions/http_api.py`**

- 从 `session_preferences` 导入 `default_model`、`default_effort`（可起别名避免与 helper 混淆）。
- 实现 `default_model_value(mon, sid, detail)`：
  - `selected = mon.preferences.get(sid)`；`h = mon.hosted_by_sid.get(sid)`；
  - 若 `selected is None` 且存活托管进程有 `applied_model` 或 `init_model`，返回之；
  - 否则返回 `default_model(mon.claude_args)`（非空时）；
  - 否则若 `selected is None` 返回 `detail.get("model") or None`；
  - 否则 `None`。
- 实现 `default_effort_value(mon, sid)`：
  - `selected = mon.efforts.get(sid)`；托管存活、`selected is None` 且 `applied_effort_known` 为真时返回 `(applied_effort, True)`；
  - 否则 `default_effort(mon.claude_args)` 非空返回 `(value, True)`；
  - 否则 `(None, False)`。
- 在 `GET /sessions/<id>` 与 `_snapshot(only)` 的 detail 中写入 `default_model`、`default_effort`、`default_effort_known`。
- `GET /cc-switch?cwd=` 返回 `{**mon.cc_switch.status(cwd), "default_model": default_model(mon.claude_args), "default_effort": default_effort(mon.claude_args)}`（仍只对已知项目调用一次 `status`）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_api_projection.py' -v` 和 `... -p 'test_management_api.py' -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add claude_sessions/http_api.py tests/test_api_projection.py tests/test_management_api.py
git commit -m "feat: 接口投影默认模型与思考档位"
```

---

### Task 4: 前端默认选项显示实际值

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 3 详情与 `/cc-switch` 响应的 `default_model` / `default_effort` / `default_effort_known`。
- Produces: `DEFAULT_MODEL_LABEL = "默认（清除 Web 覆盖）"`、`composerDefaultState(key)`、`applyComposerDefaults(key, d)`、`syncDefaultOptionLabels(key)`、`defaultModelOptionLabel(model)`。

- [ ] **Step 1: Write failing frontend test**

新增：

```javascript
test('模型和思考默认选项显示实际默认值', () => {
  const b = boot();
  b.run('curPanel={type:"conv",key:"sid"}');
  const modelSel = b.node('modelsel');
  modelSel.options = [{value:'default', textContent:'默认（清除 Web 覆盖）'},
                      {value:'custom', textContent:'自定义 ID'}];
  const effortSel = b.node('effortsel');
  effortSel.options = [{value:'default', textContent:'默认'}, {value:'high', textContent:'high'}];
  b.run('applyComposerDefaults("sid", {default_model:"m-1", default_effort:"high", default_effort_known:true})');
  assert.equal(modelSel.options[0].textContent, '默认（m-1）');
  assert.equal(effortSel.options[0].textContent, '默认（high）');
  b.run('applyComposerDefaults("sid", {default_model:null, default_effort:null, default_effort_known:true})');
  assert.equal(modelSel.options[0].textContent, '默认（清除 Web 覆盖）');
  assert.equal(effortSel.options[0].textContent, '默认（模型默认）');
  b.run('applyComposerDefaults("sid", {default_effort_known:false})');
  assert.equal(effortSel.options[0].textContent, '默认');
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test tests/test_frontend_controls.js`
Expected: FAIL（`applyComposerDefaults is not defined`）

- [ ] **Step 3: Implement in `templates/index.html`**

- 模型控件区新增：
  - `const DEFAULT_MODEL_LABEL = "默认（清除 Web 覆盖）";`
  - `const composerDefaults = Object.create(null);`
  - `composerDefaultState(key)` 返回 `{model: null, effort: null, effortKnown: false}` 的按键缓存。
  - `defaultModelOptionLabel(model)`：非空返回 `` `默认（${model}）` ``，否则 `DEFAULT_MODEL_LABEL`。
  - `setComposerOptionLabel(sel, value, label)`：在 `sel.options` 中找 `value` 的项并设置 `textContent`（找不到忽略）。
  - `syncDefaultOptionLabels(key)`：按 `composerDefaultState(key)` 更新 `modelsel` 的 `default` 项与 `effortsel` 的 `default` 项；思考项文案规则为已知档位 `` `默认（${effort}）` ``、已知为 null `"默认（模型默认）"`、未知 `"默认"`。
  - `applyComposerDefaults(key, d)`：按字段存在性更新缓存：`default_model` 非空字符串否则 `null`；`default_effort` 非空字符串则 `effort` 为该值且 `effortKnown = true`，否则 `effort = null`、`effortKnown = false`；若存在 `default_effort_known` 则覆盖 `effortKnown`；最后 `if(panelMatch(key)) syncDefaultOptionLabels(key)`。
- 接入点：
  - `modelControlsHtml()` 的默认 option 用 `${DEFAULT_MODEL_LABEL}`。
  - `updateModelOptions(key, options)` 的默认 option 用 `defaultModelOptionLabel(composerDefaultState(key).model)`，重建后调用 `syncDefaultOptionLabels(key)`。
  - `loadModelOptions(key, cwd)`：拿到 `data` 后先 `applyComposerDefaults(key, data)`，再 `updateModelOptions(key, data.model_options)`。
  - `bindModel(key, selected)` 末尾调用 `syncDefaultOptionLabels(key)`。
  - `updateHostedControls(d, approvalVersion)`：`const key = d && (d.id || view.session); if(key) applyComposerDefaults(key, d);`

- [ ] **Step 4: Run test to verify it passes**

Run: `node --test tests/test_frontend_controls.js`
Expected: PASS（既有测试也全部通过；无 `default_*` 字段的 `/cc-switch` 响应保持原默认文案）

- [ ] **Step 5: Commit**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 对话页默认模型与思考档位显示实际值"
```

---

### Task 5: `/` 指令按使用频率排序

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: 现有 `filterCommands(commands, token)`、两处发送成功分支（`bindNewBox`、`bindSendBox` 的 202 分支）。
- Produces: `COMMAND_FREQ_KEY = "slash_cmd_freq"`、`loadCommandFreq()`、`recordCommandUse(text)`、`sortCommandsByFrequency(commands)`；`filterCommands` 返回按频率降序、同频保持原顺序的结果。

- [ ] **Step 1: Write failing tests**

新增两个测试：

```javascript
test('指令提示按使用频率排序，次数相同保持原顺序', () => {
  const b = boot();
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.run('recordCommandUse("/review")');
  b.run('recordCommandUse("/review with args")');
  b.run('recordCommandUse("/model sonnet")');
  b.run('recordCommandUse("not a command")');
  assert.equal(b.run('loadCommandFreq().review'), 2);
  assert.equal(b.run('JSON.stringify(filterCommands(["model","compact","review"], "/"))'),
               '["review","model","compact"]');
  b.context.localStorage = {getItem(){ throw Error("blocked"); }, setItem(){ throw Error("blocked"); }};
  assert.equal(b.run('JSON.stringify(filterCommands(["model","compact"], "/m"))'), '["model"]');
});

test('发送成功后才记录斜杠指令使用次数', async () => {
  let accept = true;
  const b = boot(async url => {
    if(url === '/sessions/sid/message')
      return accept ? {ok:true, status:202, json:async()=>({job_id:'j-1'})}
                    : {ok:false, status:409, json:async()=>({error:'busy'})};
    if(url === '/jobs/j-1') return response({status:'done'});
    if(url === '/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.context.setTimeout = fn => { fn(); return 1; };
  b.run('view={session:"sid"}; curPanel={type:"conv",key:"sid"}; modelDraft("sid", null); bindSendBox("sid", {})');
  b.node('msgbox').value = '/compact';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().compact'), 1);
  accept = false;
  b.node('msgbox').value = '/compact again';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().compact'), 1, '失败请求不计数');
});

test('新建会话发送成功也记录斜杠指令使用次数', async () => {
  const b = boot(async url => {
    if(url === '/new') return {ok:true, status:202, json:async()=>({job_id:'j-1'})};
    if(url === '/jobs/j-1') return response({status:'done'});
    throw Error('unexpected fetch ' + url);
  });
  const store = {};
  b.context.localStorage = {
    getItem(k){ return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v){ store[k] = String(v); },
  };
  b.context.setTimeout = fn => { fn(); return 1; };
  b.run('view={project:"/p",session:null,new:true}; renderMain=()=>{}; curPanel={type:"new",key:"/p"}; bindNewBox({cwd:"/p"})');
  b.node('msgbox').value = '/init';
  await b.node('sendbtn').onclick();
  assert.equal(b.run('loadCommandFreq().init'), 1);
});
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `node --test tests/test_frontend_controls.js`
Expected: FAIL（`recordCommandUse is not defined`）

- [ ] **Step 3: Implement in `templates/index.html`**

- `COMMAND_FREQ_KEY = "slash_cmd_freq"`；`loadCommandFreq()` 用 try/catch 读取并校验为普通对象，仅保留正整数次数，失败返回 `{}`。
- `recordCommandUse(text)`：匹配 `/^\/([^\s]+)/`；次数 +1 后 `JSON.stringify` 写回（写失败吞掉）。
- `sortCommandsByFrequency(commands)`：复制数组后按次数降序、次数相同按原下标升序（用 `{name, index}` 稳定排序），无频率数据时保持原顺序。
- `filterCommands` 过滤后再 `sortCommandsByFrequency`。
- 在 `bindNewBox` 和 `bindSendBox` 的 `r.status === 202` 成功分支（`accepted = true` 之后）各调用一次 `recordCommandUse(text)`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `node --test tests/test_frontend_controls.js`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 斜杠指令提示按使用频率排序"
```

---

### Task 6: 文档与全量验证

**Files:**
- Modify: `CLAUDE.md`

**Interfaces:**
- Consumes: Task 1–5 完成的功能。
- Produces: 与代码一致的架构说明与全量测试结果。

- [ ] **Step 1: Update `CLAUDE.md`**

在「思考档位（effort）」「展示打码/前端/HTML 指令提示」相关段落补充：
- 托管进程在 initialize、`system/init`、`set_model` / `set_effort` 后异步查询 `get_settings`，只记 `applied.model` / `applied.effort`（不保存 `sources`），并捕获 init 的 `model`；
- detail 的 `default_model` / `default_effort` / `default_effort_known` 与 `/cc-switch` 回退规则，以及对话页「默认」选项括号显示；
- `/` 提示按 localStorage `slash_cmd_freq` 频率排序、202 后计数。

- [ ] **Step 2: Render template once to catch Jinja braces**

Run: `PYTHONPATH=. uv run python -c "from claude_sessions import http_api; http_api._jinja.get_template('index.html'); print('ok')"`
Expected: `ok`（若报 Jinja 语法错误，检查内联脚本中是否出现连续两个左花括号）

- [ ] **Step 3: Run full test suites**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`
Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 PASS

- [ ] **Step 4: Commit**

```bash
git add CLAUDE.md
git commit -m "docs: 默认值标注与指令频率排序"
```