# 对话降噪与站内提示 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 会话视图加"降噪"开关，隐藏已完成的工具卡；提醒开关在页面可见时改为站内提示条，页面隐藏时仍发浏览器通知。

**Architecture:** 两项都只改 `templates/index.html`。降噪的标记在渲染时打好、与开关状态无关，切换只改 body 上的 `quiet` 类，所以不触发重新渲染。提示条的状态是一个内存数组，整段写进 body 顶层的 `#toasts`；`maybeNotify` 先算出类别、会话与去重键，再按页面是否可见分流。

**Tech Stack:** 现有自包含 SPA（无框架、无新依赖）；测试沿用 `node --test` 的 vm 沙箱装置。

**Spec:** `docs/superpowers/specs/2026-12-06-conv-quiet-and-toasts-design.md`

## Global Constraints

- 不改后端；改动限于 `templates/index.html`、`tests/test_frontend_controls.js` 与 `CLAUDE.md`。
- 数值：提示条最多 3 条、每条 6 秒；降噪切换前距底 80px 内视为贴底；其余阈值沿用现有常量。
- 降噪标记不得依赖开关状态：切换不能改变渲染签名，也不能重新解析 Markdown。
- 只有入场的一次过渡，不做持续动画。
- 文案与注释用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

规格隐含、但容易被漏掉的输入，每条都钉在负责它的任务上：

1. **页面隐藏时，正开着的那个会话来了事件**：仍要发浏览器通知（人没在看）——Task 3。
2. **全局与单会话两路 SSE 重复投递同一事件**：提示条不能出现两条——Task 3。
3. **降噪开着时新来的工具调用**：运行中立即可见，完成后自动隐藏，不需要刷新——Task 1。
4. **关掉提醒开关时已经显示的提示条**：立即消失——Task 4。
5. **窄屏键盘弹出时来提示**：不能压住输入框——Task 4。

---

### Task 1: 降噪的渲染标记与样式

**Files:**
- Modify: `templates/index.html`（`toolPartHtml` 约 2435–2464 行、`toolGroupHtml` 约 2465–2488 行、
  `convGroupHtml` 约 2588–2595 行；样式加在 `#zenbtn.on` 之后，约 343 行）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Produces（Task 2 依赖这些约定）：
  - 可隐藏的元素带属性 `data-qhide="1"`
  - 降噪后没有任何可见内容的消息块带属性 `data-qempty="1"`
  - `quietKeeps(parts) -> bool`：这组 part 在降噪后是否还有可见内容
  - body 类 `quiet`，样式两条：`body.quiet [data-qhide="1"]{display:none!important}`、
    `body.quiet .msg[data-qempty]{display:none}`

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('降噪标记：完成的工具卡可隐藏，未完成与交互类保持可见', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  const tool = p => b.run(`toolPartHtml(${JSON.stringify(p)})`);
  assert.match(tool({type:"tool",tool_use_id:"t1",name:"Bash",input:"ls",result:{kind:"text",text:"ok"}}),
    /<details class="tool-details[^>]*data-qhide="1"/);
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t2",name:"Bash",input:"ls"}), /data-qhide="1"/, '待结果');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t3",name:"Bash",input:"ls",result:{is_error:true,text:"boom"}}),
    /data-qhide="1"/, '失败');
  b.run('convState.detail={state:"working",subagents:[]}');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t4",name:"Read",input:{file_path:"a"}}), /data-qhide="1"/, '运行中');
  assert.doesNotMatch(tool({type:"tool",tool_use_id:"t5",name:"Agent",input:{description:"x"},result:{text:"report"}}),
    /data-qhide="1"/, 'Agent 卡');
  const group = parts => b.run(`toolGroupHtml(${JSON.stringify(parts)})`);
  const ok = {type:"tool",name:"Read",input:{},result:{kind:"text",text:"1"}};
  const bad = {type:"tool",name:"Read",input:{},result:{is_error:true,text:"x"}};
  assert.match(group([{...ok,tool_use_id:"a"},{...ok,tool_use_id:"b"}]), /<details class="tool-group"[^>]*data-qhide="1"/);
  assert.doesNotMatch(group([{...ok,tool_use_id:"a"},{...bad,tool_use_id:"b"}]), /<details class="tool-group"[^>]*data-qhide="1"/);
  assert.equal((tool({type:"tool_result",tool_use_id:"o1",content:"late result"}).match(/data-qhide="1"/g) || []).length,
    2, '成功的独立结果整体隐藏');
  assert.doesNotMatch(tool({type:"tool_result",tool_use_id:"o2",is_error:true,content:"late failure"}), /data-qhide="1"/);
  assert.match(tool({type:"tool_note",text:"备注"}), /data-qhide="1"/);
  assert.match(html, /body\.quiet \[data-qhide="1"\]\{display:none!important\}/);
  assert.match(html, /body\.quiet \.msg\[data-qempty\]\{display:none\}/);
  assert.equal((html.match(/body\.quiet [^{]*\{/g) || []).length, 2,
    '降噪只有这两条选择器，流式预览等其余元素不受影响');
});

test('降噪标记：只剩已完成工具调用的消息块整块隐藏', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  const html = parts => b.run(`convGroupHtml({role:"assistant",ts:0,parts:${JSON.stringify(parts)}})`);
  const done = {type:"tool",tool_use_id:"a",name:"Read",input:{},result:{kind:"text",text:"1"}};
  assert.match(html([done]), /class="msg assistant" data-qempty="1"/);
  assert.doesNotMatch(html([{type:"text",text:"结论"},done]), /data-qempty/);
  assert.doesNotMatch(html([{type:"tool",tool_use_id:"a",name:"Bash",input:{}}]), /data-qempty/, '运行中的工具');
  assert.doesNotMatch(html([{type:"tool",tool_use_id:"a",name:"Agent",input:{},result:{text:"report"}}]), /data-qempty/);
  assert.doesNotMatch(html([{type:"error",text:"boom"}]), /data-qempty/);
  assert.doesNotMatch(html([{type:"command",command:"/clear"}]), /data-qempty/, '命令气泡');
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 两个新用例 FAIL（工具卡上没有 `data-q`，消息块上没有 `data-qempty`）

- [x] **Step 3: 实现**

- `quietKeeps(parts)`：`tool` 类 part 在属于 `TOOL_NO_GROUP` 或 `toolStatus(p) !== "done"` 时可见；
  `tool_result` 只在 `is_error` 时可见；`tool_note` 不可见；其余类型（文本、图片、思考、压缩、
  命令、错误等）都可见。全部不可见才返回 `false`。
- `toolPartHtml`：工具卡在 `toolStatus(p) === "done"` 时带 `data-qhide="1"`；独立展示的成功
  `tool_result` 给标签行和结果各带一个（结果包一层 `<div>`）；`tool_note` 的 `<div class="sysbody">`
  带标记。失败的独立结果不带。
- `toolGroupHtml`：组内全部 `toolStatus(p) === "done"` 时 `<details class="tool-group">` 带标记。
- `convGroupHtml`：`!quietKeeps(g.parts)` 时 `<div class="msg …">` 带 `data-qempty="1"`。
- `#zenbtn.on` 之后加两条样式与一行注释（标记渲染时打好，切换只改 body 类）。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 对话消息块与工具卡打好降噪标记"
```

---

### Task 2: 降噪开关

**Files:**
- Modify: `templates/index.html`（会话头模板 `#zenbtn` 之后，约 3008 行；会话头按钮绑定，约 3028–3035 行；
  `setZen` 之后，约 4070 行；`renderMain` 里的 `applyZen()` 调用之后，约 4090 行）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 1 的 body 类 `quiet` 与按钮点亮样式（`#quietbtn.on` 同 `#zenbtn.on`）。
- Produces:
  - `let quietPref: boolean`（localStorage 键 `quiet`）
  - `applyQuiet() -> None`：`main.convview && quietPref` 时给 body 加 `quiet`，并同步按钮的 `.on` 与 `aria-pressed`
  - `setQuiet(on) -> None`
  - 会话头按钮 `#quietbtn`

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('降噪开关：会话头按钮切换、仅会话视图生效、偏好跨视图保留、与沉浸独立', async () => {
  const b = boot(async url => {
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/project',state:'idle',
      tokens:{},tool_uses:{},subagents:[],tasks:[]});
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    return response({});
  });
  const store = {};
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  await b.run('view={project:"/project",session:"sid",new:false}; renderConversation("sid",true)');
  assert.match(b.node('main').innerHTML, /id="quietbtn"[^>]*aria-pressed="false"/);
  const btn = b.node('quietbtn');
  b.node('main').classList.add('convview');
  btn.click();
  assert.equal(btn.dataset.attr_aria_pressed, 'true');
  assert.ok(btn.classList.contains('on'));
  assert.ok(b.context.document.body.classList.contains('quiet'), '会话视图开启降噪');
  assert.equal(store.quiet, '1');
  // 离开会话视图：降噪解除、偏好保留
  b.node('main').classList.remove('convview');
  b.run('applyQuiet()');
  assert.equal(b.context.document.body.classList.contains('quiet'), false);
  assert.equal(b.run('quietPref'), true);
  // 再次进入会话视图：按偏好恢复
  b.run('view={project:null,session:"sid",pending:false,hosted:false}; renderMain()');
  await flush();
  assert.ok(b.context.document.body.classList.contains('quiet'), '重回会话视图恢复降噪');
  assert.equal(b.context.document.body.classList.contains('zen'), false, '降噪不牵动沉浸');
  // 两者互相独立
  b.run('setZen(true)');
  assert.ok(b.context.document.body.classList.contains('quiet'));
  assert.ok(b.context.document.body.classList.contains('zen'), '可以同时开');
  b.node('quietbtn').click();
  assert.equal(b.context.document.body.classList.contains('quiet'), false);
  assert.equal(store.quiet, '0');
  assert.ok(b.context.document.body.classList.contains('zen'), '关闭降噪不牵动沉浸');
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 新用例 FAIL（`main.innerHTML` 里没有 `id="quietbtn"`）

- [x] **Step 3: 实现**

- 会话头模板：`#zenbtn` 之后加
  `<button class="back" id="quietbtn" title="降噪模式：隐藏已完成的工具卡，只看对话正文" aria-label="降噪模式：隐藏已完成的工具卡，只看对话正文" aria-pressed="false">≋<span class="back-label"> 降噪</span></button>`。
- `setZen` 之后加 `quietPref`（启动时读 localStorage）、`applyQuiet()` 与 `setQuiet(on)`。
  `setQuiet` 先在切换前记录 `#conv` 是否贴底（`scrollHeight - scrollTop - clientHeight < 80`），
  落盘偏好并 `applyQuiet()`，贴底时把 `#conv` 滚回底部。
- 会话头渲染处：给 `#quietbtn` 绑 `onclick = () => setQuiet(!quietPref)`，随后调用一次
  `applyQuiet()`（头部刚渲染，同步点亮与 aria 状态）。
- `renderMain` 在 `applyZen()` 之后调用 `applyQuiet()`。
- 样式：`#quietbtn.on{border-color:var(--acc);color:var(--acc)}`。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 会话视图降噪开关，隐藏已完成的工具卡"
```

---

### Task 3: 提醒开关与事件分流

**Files:**
- Modify: `templates/index.html`（`notifyOn`、`maybeNotify`、`updateNotifyBtn`，约 1637–1688 行；
  🔔 点击处理，约 4421–4439 行）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Produces（Task 4 依赖）：
  - `alertOn() -> boolean`：localStorage 的 `notify` 为 `"1"`
  - `notifyOn() -> boolean`：`alertOn()` 且浏览器支持 Notification 且权限已授予
  - `openSessionFromAlert(sid) -> None`：跳转到会话（通知的 `onclick` 与提示条点击共用）
  - `const toasts = []`，元素 `{key, kind, sid, title, body, until}`，`kind` 取 `"reply" | "approval" | "failed"`
  - `pushToast(kind, sid, title, body, key) -> None`：入数组、`until = Date.now() + 6000`、
    超过 3 条时移除最旧的。本任务只维护数组，渲染在 Task 4 接上。

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('提醒开关：开启不再因权限被拒而中止，页面隐藏仍需权限才发通知', async () => {
  const store = {};
  let asked = 0;
  const Notification = {permission:'denied', requestPermission:async () => { asked++; return 'granted'; }};
  const notes = [];
  const b = boot(undefined, {Notification});
  b.context.Notification = Notification;
  b.context.alert = m => notes.push(m);
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(store.notify, '1', '开关先落盘');
  assert.equal(asked, 0, '已被拒绝时不再申请');
  assert.equal(notes.length, 1, '提示页面可见时仍有站内提示');
  assert.equal(b.run('alertOn()'), true);
  assert.equal(b.run('notifyOn()'), false, '没有权限就不发浏览器通知');
  assert.equal(b.node('notifybtn').textContent, '🔔');
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(store.notify, '0');
  assert.equal(b.run('alertOn()'), false);
});

test('站内提示：页面可见时走提示条，当前会话不提示；页面隐藏仍走浏览器通知', () => {
  const store = {};
  const created = [];
  function Notification(title, opts){ created.push([title, opts.tag]); this.close = () => {}; }
  Notification.permission = 'granted';
  const b = boot(undefined, {Notification});
  b.context.Notification = Notification;
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  store.notify = '1';
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:"/p",session:"a",new:false}');
  const reply = (sid, n) => JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+n, last:'好了', duration:120}});
  b.context.document.hidden = false;
  b.run(`maybeNotify(${reply('a', 1)})`);
  assert.equal(b.run('toasts.length'), 0, '正开着的会话不提示');
  b.run(`maybeNotify(${reply('b', 2)})`);
  assert.equal(b.run('toasts.length'), 1);
  assert.equal(b.run('toasts[0].sid'), 'b');
  assert.equal(b.run('toasts[0].kind'), 'reply');
  assert.equal(created.length, 0, '页面可见时不发浏览器通知');
  b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:'b', data:{id:'short', last:'快', duration:5}})})`);
  assert.equal(b.run('toasts.length'), 1, '短于阈值的回合不提示');
  b.run(`maybeNotify(${reply('b', 2)})`);
  assert.equal(b.run('toasts.length'), 1, '两路重复投递在 5 秒冷却内不重复');
  b.context.document.hidden = true;
  b.run(`maybeNotify(${reply('a', 3)})`);
  assert.equal(created.length, 1, '页面隐藏时当前会话的事件仍发浏览器通知');
  store.notify = '0';
  b.context.document.hidden = false;
  b.run(`maybeNotify(${reply('b', 4)})`);
  assert.equal(b.run('toasts.length'), 1, '开关关闭时不提示');
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 两个新用例 FAIL（`alertOn` 未定义；页面可见时 `toasts` 不出现）

- [x] **Step 3: 实现**

- `alertOn()`、`notifyOn()`，并把 `updateNotifyBtn()` 的文案改成两档：开关开且浏览器通知可用时
  "提醒已开启（页面可见时显示站内提示，隐藏时发浏览器通知），点击关闭"；开关开但浏览器不支持或
  未授权时"提醒已开启（页面可见时显示站内提示；浏览器通知不可用或未授权），点击关闭"；关闭时
  "开启提醒（页面可见时显示站内提示，隐藏时发浏览器通知）"。图标仍按开关状态取 🔔 / 🔕。
- `maybeNotify(msg)` 的分流顺序（测试只断言结果，顺序由这里定）：
  1. 没有 `msg.type` 直接返回；按 `document.hidden` 决定本次门槛，可见看 `alertOn()`，隐藏看 `notifyOn()`。
  2. 算 `kind`（现有规则不变）；短回合过滤（现有规则不变）。
  3. 取 `sid`；页面可见且 `view.session === sid` 时直接返回，不动冷却。
  4. 算去重键并做 5 秒冷却（现有逻辑不变）。
  5. 算标题与正文（现有逻辑不变）；页面可见时 `pushToast(kind, sid, title, body, key)` 后返回，
     否则走原来的 `new Notification`。
- `openSessionFromAlert(sid)`：`window.focus()` 存在才调用，再按现有 `onclick` 的方式 `navigate`；
  通知的 `onclick` 改为调用它。
- 🔔 点击处理：开启时先 `localStorage.setItem("notify", "1")`；不支持 Notification 时
  `alert("当前浏览器不支持浏览器通知：页面可见时仍会显示站内提示")`；权限是 `denied` 时
  `alert("浏览器已拒绝通知权限，页面可见时仍会显示站内提示；如需页面隐藏时也提醒，请在地址栏的站点设置中允许通知")`；
  否则权限未授予时在同一个手势里 `await Notification.requestPermission()`。关闭分支暂不改（Task 4 接上）。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 提醒开关独立于通知权限，页面可见时生成站内提示"
```

---

### Task 4: 提示条展示

**Files:**
- Modify: `templates/index.html`（body 顶层容器，约 450–452 行；样式加在 `#queuepop[hidden]` 之后；
  `pushToast`；🔔 点击处理的关闭分支；`renderMain` 末尾与 `autosizeComposer` 末尾）
- Modify: `CLAUDE.md`（"前端"一节）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 3 的 `toasts`、`pushToast`、`openSessionFromAlert`。
- Produces:
  - `renderToasts() -> None`
  - `dismissToasts(now = Date.now()) -> None`
  - `updateToastOffset() -> None`：把 `--toast-bottom` 写到 `document.documentElement`，
    值为"键盘之上那条边到发送区（连同其上方可见的状态胶囊）顶边的距离 + 8px"，量不到坐标时退回
    "发送区高度 + 8px"，不在会话视图时为 `"16px"`

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('提示条：渲染到 body 顶层、最多 3 条、到期消失、点击跳转', async () => {
  const store = {notify:'1'};
  const b = boot(frontendFetch);
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"},' +
    '{id:"c",title:"丙",project:"/p"},{id:"d",title:"丁",project:"/p"}]; toasts.length=0; notifyCooldown.clear(); ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  let n = 0;
  for(const sid of ['a','b','c','d'])
    b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+(++n), last:'完成', duration:120}})})`);
  assert.equal(b.run('toasts.length'), 3, '最多叠 3 条');
  assert.equal(b.node('toasts').hidden, false);
  assert.equal((b.node('toasts').innerHTML.match(/class="toast /g) || []).length, 3);
  assert.doesNotMatch(b.node('toasts').innerHTML, /甲/, '最旧的被移除');
  assert.match(b.node('toasts').innerHTML, /class="toast reply" data-sid="d"/);
  b.node('toasts').dispatchEvent({type:'click', target:{dataset:{sid:'d'}, closest:() => null}});
  await flush();
  assert.equal(b.run('view.session'), 'd', '点击跳到对应会话');
  b.run('dismissToasts(Date.now() + 7000)');
  assert.equal(b.node('toasts').hidden, true, '到期后消失');
  // 关掉提醒开关：已经显示的提示条立即消失
  const again = {type:'turn_finished', session:'b', data:{id:'t9', last:'又完成', duration:120}};
  b.run(`maybeNotify(${JSON.stringify(again)})`);
  assert.equal(b.node('toasts').hidden, false);
  b.node('notifybtn').dispatchEvent({type:'click'});
  await flush();
  assert.equal(b.run('toasts.length'), 0);
  assert.equal(b.node('toasts').hidden, true);
  assert.match(html, /<div id="toasts"[^>]*aria-live="polite"/);
});

test('提示条：可用高度不够时从最旧的起整条移除，不遮会话头', () => {
  const b = boot();
  b.context.localStorage = {getItem:k => k === 'notify' ? '1' : null};
  const box = b.node('toasts');
  box.clientHeight = 100;   // 放不下两条（每条 60px）
  Object.defineProperty(box, 'scrollHeight',
    {get:() => 60 * (box.innerHTML.match(/class="toast /g) || []).length});
  b.run('sessions=[{id:"a",title:"甲",project:"/p"},{id:"b",title:"乙",project:"/p"},{id:"c",title:"丙",project:"/p"}]; ' +
    'view={project:null,session:null,new:false}');
  b.context.document.hidden = false;
  for(const sid of ['a','b','c'])
    b.run(`maybeNotify(${JSON.stringify({type:'turn_finished', session:sid, data:{id:'t'+sid, last:'完成', duration:120}})})`);
  assert.equal(b.run('toasts.length'), 1, '只放得下一条');
  assert.equal(b.run('toasts[0].sid'), 'c', '留下最新的');
  // 顶部的会话头始终留出来，但至少容得下一条：宽屏按默认间距，窄屏再扣掉键盘高度
  assert.match(html, /#toasts\{[^}]*max-height:max\(76px, calc\(100% - var\(--toast-bottom,16px\) - var\(--toast-reserve,120px\)\)\)/);
  assert.match(html, /#toasts\{[^}]*max-height:max\(76px, calc\(100% - var\(--keyboard-height,0px\) - var\(--toast-bottom,16px\)/);
});

test('提示条位置：会话视图里让出发送区高度，列表页用默认间距', () => {
  const b = boot();
  const style = {setProperty(k, v){this[k] = v;}};
  b.context.document.documentElement = {style};
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({height:132})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '140px');
  // 量得到坐标时按"键盘之上那条边到发送区顶边"算，发送区上方浮着的状态胶囊一并让开
  b.context.window.innerHeight = 800;
  b.context.document.querySelector = sel => ({getBoundingClientRect: () => sel.endsWith('.composer-status')
    ? {top:640, height:26} : {top:686, height:88}});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '168px');   // 800 - 0 - 640 + 8
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({top:686, height:88})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '122px');   // 胶囊收起：800 - 0 - 686 + 8
  b.context.window.getComputedStyle = () => ({getPropertyValue: () => '300px'});
  b.context.document.querySelector = () => ({getBoundingClientRect: () => ({top:191, height:88})});
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '317px');   // 键盘 300px：800 - 300 - 191 + 8
  delete b.context.window.getComputedStyle;
  b.context.document.querySelector = () => null;
  b.run('updateToastOffset()');
  assert.equal(style['--toast-bottom'], '16px');
  assert.match(html, /#toasts\{position:fixed[^}]*bottom:var\(--toast-bottom,16px\)/);
  assert.match(html, /#toasts\{[^}]*bottom:calc\(var\(--keyboard-height,0px\) \+ var\(--toast-bottom,16px\)\)/);
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 两个新用例 FAIL（`renderToasts` 未定义；`#toasts` 不在模板里）

- [x] **Step 3: 实现**

- 模板：`#queuepop` 之前加 `<div id="toasts" hidden aria-live="polite"></div>`。
- 样式：`#toasts{position:fixed;z-index:190;right:16px;bottom:var(--toast-bottom,16px);display:flex;
  flex-direction:column;justify-content:flex-end;gap:8px;width:min(80vw,340px);overflow:hidden}`、
  `#toasts[hidden]{display:none}`；限高 `max-height:max(76px, calc(100% - var(--toast-bottom,16px)
  - var(--toast-reserve,120px)))`（顶部给会话头留出一块，至少容得下一条）；窄屏（`max-width:768px`）
  改到 `left:8px;right:8px;width:auto`，纵向位置 `bottom:calc(var(--keyboard-height,0px) +
  var(--toast-bottom,16px))`，限高再扣掉键盘高度；`.toast` 的入场过渡只做一次（只有新入场的条目带
  `data-enter` 才播 `animation: toast-in .18s ease-out`，整段重写时旧条不闪），按 `kind` 区分左边框颜色。
- `pushToast` 末尾调用 `renderToasts(key)` 与 `dismissToasts()`。
- `renderToasts(enterKey)`：先调 `updateToastOffset()`，再整段写入 `#toasts` 的 `innerHTML`，每条
  `<div class="toast <kind>" data-sid="<sid>" role="status">`（新入场的带 `data-enter`），内含类别图标
  （reply 💬、approval ✋、failed ⚠️）、标题与正文（最多 140 字，由样式限成两行）；数组为空时
  `hidden = true`。叠不下时（`scrollHeight > clientHeight + 1`）从最旧的起整条移除再重写，至少留一条。
- `dismissToasts(now)`：移除 `until <= now` 的条目并重渲染；之后用单个 `setTimeout`
  排到最早一条的 `until`，没有剩余条目就不排。
- `#toasts` 的点击用事件委托：取 `closest(".toast")`（没有 `closest` 时用 `e.target`）的
  `dataset.sid`，调用 `openSessionFromAlert(sid)`。在 🔔 处理器旁边绑定一次。
- 🔔 关闭分支：清空 `toasts` 并 `renderToasts()`。
- `updateToastOffset()`：查 `main.convview .composer` 与 `main.convview .composer-status`（发送区上方
  的状态胶囊，不可见时不算），取两者顶边里较高的一个，`--toast-bottom` = `window.innerHeight` −
  `--keyboard-height` − 顶边 + 8；量不到坐标时退回"发送区高度 + 8px"。`renderMain` 开头（`convview`
  切换之后，对各视图出口都成立）、`autosizeComposer` 末尾与 `renderToasts` 里各调用一次。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 在真实浏览器里看一眼**

起服务后在桌面宽度与 375px 宽的窄屏各触发一次（让另一个会话产生新回复），确认：宽屏在右下角；
窄屏在发送区之上、键盘弹出时在键盘之上；不遮挡会话头的返回按钮；点一下跳到对应会话。
同时把会话视图的"降噪"打开，确认运行中的工具卡仍然出现、完成后自动收起；
消息区贴着底部时切换降噪，切换后仍然贴底；停在历史位置时切换，阅读位置基本不动。

- [x] **Step 6: 更新 `CLAUDE.md`**

"前端"一节的两处：

1. "通知与连接健康"条目里，把"浏览器通知（header 🔔 开关存 localStorage `notify`，权限在用户手势里申请）"
   改为下面这句，其后的"按 kind+sid+id 5 秒冷却去重"等说明保持不变：

```markdown
提醒（header 🔔 开关存 localStorage `notify`；权限在用户手势里申请，被拒或浏览器不支持时开关仍可开）
只由实时 SSE 事件驱动，按页面是否可见分流：隐藏时发浏览器通知（需通知权限），可见时显示站内提示条
（body 顶层 `#toasts`，宽屏右下角，窄屏在发送区与键盘之上；最多 3 条、6 秒消失、点击跳到对应会话；
正开着的会话不提示，关掉开关立即清空），两条通道共用短回合阈值与冷却，
```

2. 沉浸模式那一段的末尾（"⛶ 按钮点亮与 aria 状态绑定当前视觉态。"之后）接上：

```markdown
另有**降噪模式**：会话头 ≋ 按钮切换 `body.quiet`（偏好存 localStorage `quiet`，仅会话视图生效，
与沉浸模式互相独立）。可隐藏元素在渲染时打好标记——"完成"的工具卡、全部完成的同名工具组、
成功的独立工具结果与备注带 `data-qhide="1"`，降噪后没有可见内容的消息块带 `data-qempty`——
切换只改 body 类，不重新渲染、不重新解析 Markdown；运行中、失败、未完成、待结果的工具卡，
以及 Agent 卡、提问与审批卡、错误、文本、图片、思考、压缩标记、命令气泡始终可见。
```

- [x] **Step 7: 提交**

提交前对照最终代码，把执行中出现的偏差写回本计划文件，并勾选已完成的步骤；
设计文档 `docs/superpowers/specs/2026-12-06-conv-quiet-and-toasts-design.md` 尚未入库，一并加入。

```bash
git add templates/index.html tests/test_frontend_controls.js CLAUDE.md docs/superpowers/plans/2026-12-06-conv-quiet-and-toasts.md docs/superpowers/specs/2026-12-06-conv-quiet-and-toasts-design.md
git commit -m "feat: 页面可见时的站内提示条"
```

---

## 收尾核对

- `node --test tests/test_frontend_controls.js` 全部 pass；
  `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'` 仍然 OK（后端未改，防止误伤）。
- 对照 spec 的"明确不做"：没有引入提示音、按会话静音、自定义降噪规则、权限被拒后的重复引导。

## 实施说明（2026-12-06）

按用户指定的方式执行：一个子代理按 Task 1–4 顺序实施，与第 1 批的后端并行（文件不重叠），每个任务
只跑前端测试并提交；全部落地后集中测试、修复。提交依次为 `5709ebd`、`4845be0`、`8132938`、
`acc295b`，集中测试后的修正为 `40084f0`，文档单独提交。

### 与原计划的偏差（上面的代码块与步骤已改成最终版本）

1. `updateToastOffset()` 放在 `renderMain` 开头（`convview` 切换之后）而不是末尾：`renderMain` 对
   待审批、托管、会话视图有提前 return，放末尾时离开会话视图去这两个列表不会复位。
2. 入场过渡只加在新入场的条目上（`data-enter`）：整段重写 `innerHTML` 会让旧条在新条到达、旧条
   到期时各闪一次。
3. 位置改按坐标算（集中测试修正）：原计划"发送区高度 + 8px"在桌面端会压到发送区顶边 4px，
   iPhone 的底部安全区会让重叠更大，还会盖住发送区上方的状态胶囊（发送状态/当前步骤）。现在取
   "键盘之上那条边到发送区与状态胶囊顶边的距离 + 8px"，每次显示前重算。
4. 叠不下时从最旧的起整条移除（集中测试修正）：375×667 的窄屏键盘弹出、上方又有状态胶囊时，
   3 条提示会顶出屏幕上沿并盖住会话头。`#toasts` 限高并给会话头留出 120px，至少保留最新一条。
   新增用例"提示条：可用高度不够时从最旧的起整条移除，不遮会话头"。
5. `#notifybtn` 的初始 title 与系统面板"短回合不提醒"的悬停说明随语义更新（原文只提浏览器通知）。
6. 文档步骤（`CLAUDE.md`、设计文档、本文件）不由子代理完成，统一放在最后的文档提交里。

### 集中测试记录

- `node --test tests/test_frontend_controls.js` 189 个全过（基线 179）；后端全量 394 个通过。
- 系统 Chrome（headless，Playwright）连隔离实例，45 项核对全部通过、无页面错误：
  - 宽屏：列表页提示条在右下角（距右、距底 16px），约 6 秒后消失；会话视图里在发送区上方 8px，
    状态胶囊显示时让到胶囊之上；正开着的会话不提示；点击跳到对应会话。
  - 提醒开关：权限被拒时开启会弹一次说明、开关保持打开、页面可见仍有提示条；关闭后已显示的
    提示条立即消失；权限可用时 `notifyOn()` 为真。
  - 窄屏 375×667：列表页左右各留 8px；会话视图里在发送区上方 8px；模拟键盘 300px + 状态胶囊 +
    连来 3 条时只留 1 条，不压发送区、不碰会话头；降噪与沉浸可以同时开。
  - 降噪：两个会话里打开后 65/68 个可隐藏元素全部不可见、正文仍在；贴底时切换仍贴底；停在历史
    位置时切换，视野里第一条内容不变。
- 另扫 120 个真实会话（降噪打开）：6216 个可隐藏标记全部不可见，3 个只剩已完成工具的消息块整块
  隐藏，没有"未标记却整块消失"或"标记了却仍显示"的块，无页面错误。
- 没有自动化覆盖、需要用户在真机上确认的：手机键盘的真实高度（测试里用 CSS 变量模拟）、页面
  隐藏时的浏览器通知（只有单元测试）、读屏对提示条的播报。
- 子代理用量的显示路径用注入的非零值核对（当前数据里 `subagent_tokens` 恒为 0，原因见第 1 批
  计划的实施说明）。

### 审查后补充（2026-12-06，`/review-session-plan`）

7. 可隐藏标记的属性名由 `data-q="hide"` 改为 `data-qhide="1"`（上面的代码块、设计文档与
   `CLAUDE.md` 已同步）：问答卡早已用 `data-q` 存问题文本（`.choice-q`），问题恰好是 `hide` 时会被
   降噪样式误隐藏，两个含义共用一个属性名也容易误读。
- 改名后用系统 Chrome 连用户正在运行的旧后端（8765，不带 `subagent_tokens`）复核：宽屏与窄屏各
  一轮，列表加载、提示条位置、降噪后可隐藏元素全部不可见都正常，无页面错误——合并前看板连旧后端
  也不会出问题。

### 审查后补充二（2026-12-06，审查修复；设计与计划见 `2026-12-06-review-fixes*`）

8. **上一轮引入的缺陷**："叠不下就减条"原先比较 `scrollHeight`，而入场过渡那 6px 位移会被算进滚动
   高度，真实浏览器里每来一条新提示都把上一条挤掉，永远叠不到两条（上面的 45 项核对里其实已打印出
   "共 1 条"，当时被当成了到期消失）。改用子节点的 `offsetTop` / `offsetHeight` 量占用高度，
   单测的假 DOM 补上这 6px。
9. 提示条显示期间用 `ResizeObserver` 盯着发送区与状态胶囊，尺寸一变就重算位置
   （`watchToastTargets`，会话视图重画后改盯新节点，清空后断开）。
10. 只有新入场的提示条带 `role="status"`，重写回来的旧条标 `aria-hidden="true"`，读屏不再重复播报。
- 真实浏览器复核（系统 Chrome，连 8765）：宽屏连来 4 条留 3 条、窄屏无键盘留 3 条、窄屏键盘弹出
  只留 1 条；状态胶囊出现时提示条自动让到它之上、消失后回到发送区上方 8px；页面隐藏时走浏览器
  通知（可见性用 `defineProperty` 模拟——无头模式抢前台不会让页面变隐藏，Notification 用真实
  构造函数）。读屏实测仍待真机。
