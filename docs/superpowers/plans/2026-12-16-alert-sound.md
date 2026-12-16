# 提醒提示音实施计划

> **实施后的调整（2026-12-16）：** 已按本计划做完，以下是与原计划的出入，以代码为准。
> **评审后的修复（同日）：**
> - 音频未启动时的事件改为进队列、只发起一次 `resume()`，成功后按序播、被拒则清空；
>   原先每个事件各等各的恢复，会叠成一团。
> - 「点一下页面或按试听以启用提示音」并进 🔔 的悬停提示：浮层只能靠点击打开，而那次点击
>   本身已启动音频，原来那句提示在真实使用里看不到。悬停提示在音频状态变化时才重画。
> - 解锁手势补了 `click` 与 `touchend`（iOS Safari 是否把 `pointerup` 算手势未能验证）。
> - `#syspop` 限高 `100dvh` 并内部滚动：320×568 与手机横屏下底部的电源按钮原来落在视口外。
> - 补测试：待审批/失败的接线、点 🔔 启动音频、挂起排队与被拒、悬停提示。前端 270/270。
> - README（中英文）与站点文档的功能说明补上提示音。
> - 不提交、留在 `main` 的工作区改动里（用户约定“仅在用户要求时提交”）。
> - 不设主增益节点：音量直接乘在每个音符的峰值上；基音峰值由 0.5 提到 0.6 × 音量，
>   把可用响度用足。系统 Chrome 离线渲染实测（音量“高”）：新回复峰值 0.868 / 0.90 秒，
>   待审批 0.82 / 0.88 秒，失败 0.713 / 0.99 秒，都在满幅九成与 1.2 秒以内。
> - `unlockAudio()` 放在 🔔 点击处理的开头，两个分支共用。
> - 模板里不能写 `{{low: "低", …}[k]`：连续两个左花括号会被 Jinja 当成表达式，整页渲染报错，
>   而 `node --test` 不经过 Jinja、测不出来。音量档位显示名因此单独成表 `CHIME_VOLUME_LABEL`。
> - 浮层只有 340px 宽，提示音一行加了 `.sysound`（不折字、放不下的试听按钮整体换行）。
> - 自查补了一处：待播期间音频上下文被挂起时清空队列，不留永不播放的死项
>   （测试「提示音：待播期间音频被挂起时丢弃队列，不留死项」）。
> - 验证：前端 `node --test tests/test_frontend_controls.js` 267/267；Python 787/787；
>   系统 Chrome 实测页面无脚本错误、点一下页面后上下文为 `running`、闲置 70 秒后仍能立即播出。
>   **没能验证**：自动化启动的 Chrome 里页面即使最小化也是 `visible`、不点击也能出声，
>   所以“刷新后还没点过页面”与“真实后台标签页”两种状态只有单元测试覆盖；
>   数小时的长时间闲置没测；音色与响度要靠用户试听确认。

> **给实施者：**按任务执行，使用 `superpowers:executing-plans`（三个任务都改 `templates/index.html`，只能顺序做）。步骤以 `- [ ]` 跟踪。逐任务只跑点名的测试，最后一个任务集中回归，不逐任务派审查者。仅在用户要求时提交。

**目标：**新回复、待审批、任务失败三类提醒在页面开着时都播放一个专门的提示音，页面可见与隐藏都响。

**架构：**前端用 Web Audio 现场合成，不引入音频文件或依赖；入口挂在 `maybeNotify` 现有闸门之后，沿用提醒开关、短回合阈值与冷却。「系统」浮层提供开关、音量与试听。

**技术栈：**原生 Web Audio API（`AudioContext`、`OscillatorNode`、`GainNode`），`node --test` 前端测试，不新增依赖。

**设计：**[2026-12-16-alert-sound-design.md](../specs/2026-12-16-alert-sound-design.md)

## 全局约束

- 只改 `templates/index.html`、`tests/test_frontend_controls.js` 与 `CLAUDE.md`。
- 浏览器全局一律经 `window.` 访问（`window.AudioContext`）：前端测试的 `boot` 把全局放在 `window` 属性上，裸 `AudioContext` 在夹具里是未定义的。
- 峰值估算不超过满幅的九成；单次提示音总长不超过 1.2 秒；待播队列最多 2 个。
- 音量三档 `low` / `mid` / `high` 对应增益 0.4 / 0.7 / 1，默认 `high`。提示音开关默认开。
- 通知与提示条不携带会话内容；提示音不新增任何展示文本里的会话信息。
- 没注入 `AudioContext` 的既有测试必须照常通过：不支持音频时所有新增函数都安全返回。

## 审查重点

| 易踩坑的输入或状态 | 钉住行为的测试 |
| --- | --- |
| 浏览器不支持 Web Audio，或上下文创建/启动失败 | `提示音：开关关闭、未知类别、不支持或音频未启动时不播`（任务 1） |
| 刷新后还没点过页面（上下文挂起）时事件到达：不能误报“已播出”而把通知静音 | 同上，以及 `提示音：页面可见与隐藏都播，隐藏时的通知在播出后才静音`（任务 2） |
| 试听时上一个音还没播完；连发三个以上事件 | `提示音：三类事件音色不同，按音量输出，串行播放且待播有上限`（任务 1） |
| 试听按钮被 🔔 或提示音开关挡住 | `系统浮层：提示音开关、音量与试听`（任务 3） |
| 多次点击页面重复创建音频上下文 | `提示音：页面上的首次点击或按键只建一个音频上下文`（任务 1） |

## 任务 1：合成与播放

**文件：**
- 修改：`templates/index.html`（紧跟 `openSessionFromAlert` 之后、`maybeNotify` 之前）
- 测试：`tests/test_frontend_controls.js`（放在「提醒开关」测试附近）

**接口（后续任务使用）：**
- `soundOn()` → boolean：localStorage `notify_sound` 不是 `"0"`。
- `soundVolume()` → `0.4` / `0.7` / `1`：读 `notify_volume`，缺省或无法识别时为 `1`。
- `ensureAudio()` → `AudioContext` 或 `null`：懒创建单例 `audioCtx`，构造抛错或不支持时返回 `null`。
- `unlockAudio()`：调用 `ensureAudio()`，状态不是 `running` 就调 `resume()`（吞掉异常）。
- `audioHint()` → `""` / `"当前浏览器不支持提示音"` / `"点一下页面或按试听以启用提示音"`。
- `playChime(kind, preview = false)` → boolean：`true` 表示已排入播放；`false` 表示没播。
- `CHIME`：三类事件的音符表，字段 `{f, at, dur, wave}`，`wave` 缺省为正弦。

- [ ] **步骤 1：在测试文件里加假 AudioContext 夹具**

```js
// 假 Web Audio：记录调用；running 控制新建上下文是否直接可用，resumeRun 控制_resume 后是否转为运行
function fakeAudio(){
  const calls = [];
  const state = {running: false, resumeRun: false};
  class Ctx{
    constructor(){ this.state = state.running ? 'running' : 'suspended'; this.currentTime = 0; this.destination = {}; calls.push(['new']); }
    resume(){ calls.push(['resume']); if(state.resumeRun) this.state = 'running'; return Promise.resolve(); }
    advance(sec){ this.currentTime += sec; }
    createGain(){ calls.push(['gainNode']); return {gain:{setValueAtTime(v, t){calls.push(['gain', v, t]);},
      exponentialRampToValueAtTime(v, t){calls.push(['ramp', v, t]);}}, connect(n){calls.push(['gain.connect', n]);}}; }
    createOscillator(){ return {type: '', frequency:{setValueAtTime(v, t){calls.push(['freq', v, t]);}},
      connect(n){calls.push(['osc.connect', n]);}, start(t){calls.push(['start', t, this.type]);}, stop(t){calls.push(['stop', t]);}}; }
  }
  return {Ctx, calls, state};
}
```

- [ ] **步骤 2：写失败测试「提示音：三类事件音色不同，按音量输出，串行播放且待播有上限」**

  夹具：`store` 为内存 localStorage，`running = true`，`b.context.setTimeout` 换成把回调推进 `timers` 数组。
  断言：
  - `playChime('reply')` 返回 `true`，`calls` 里有 `freq` 为 1046.5 与 1568 的记录。
  - 紧接着 `playChime('approval')` 返回 `true` 且 `b.run('chimeQueue.length')` 为 `1`（当前时间没走，排在后面）。
  - 再连发两次 `playChime('failed')`：第一次 `chimeQueue.length` 为 `2`，第二次返回 `false`。
  - `b.run('audioCtx.advance(5)')` 后执行 `timers` 里的全部回调：`calls` 里出现 `freq` 1318.5；再 `advance(5)` 并执行一次后 `chimeQueue.length` 为 `0`。
  - 再 `b.run('audioCtx.advance(5)'); playChime('failed')`：`calls` 里有 `freq` 440、293.7，且对应 `start` 记录的波形为 `triangle`。
  - 音量：`store.notify_volume = 'low'` 时新一发的最大 `gain` 值小于 `high` 时的值；`high` 时的最大 `gain` 值不超过 0.9。

- [ ] **步骤 3：写失败测试「提示音：开关关闭、未知类别、不支持或音频未启动时不播」**

  断言：
  - `store.notify_sound = '0'` 时 `playChime('reply')` 为 `false`、没有 `gainNode`；`playChime('reply', true)` 为 `true`（试听不受开关限制）。
  - `playChime('other')` 为 `false`。
  - 不注入 `AudioContext`：`playChime('reply')` 为 `false`，`audioHint()` 为 `"当前浏览器不支持提示音"`。
  - `running = false`、`resumeRun = false`：`playChime('reply')` 为 `false`，`audioHint()` 为 `"点一下页面或按试听以启用提示音"`。
  - `running = false`、`resumeRun = true`：调用时返回 `false`，`await flush()` 之后 `calls` 里有 `freq` 1046.5（等启动成功后再播）。

- [ ] **步骤 4：写失败测试「提示音：页面上的首次点击或按键只建一个音频上下文」**

  断言：依次调用 `b.documentListeners.pointerup[0]()`、`b.documentListeners.keydown[0]()`、再调一次 `pointerup`，
  `calls` 里 `new` 恰好 1 次，`resume` 至少 1 次；`running = true` 时 `audioHint()` 为 `""`。

- [ ] **步骤 5：运行，确认三个新测试失败**

  运行：`node --test --test-name-pattern="提示音" tests/test_frontend_controls.js`
  预期：三个新测试失败（`playChime` 未定义），其余不运行。

- [ ] **步骤 6：实现**

  - `CHIME`：`reply` 为 C6→G6（`1046.5` 在 0 秒长 0.55，`1568` 在 0.2 秒长 0.8）；`approval` 为 E6（`1318.5`）在 0、0.18、0.36 秒三连，长 0.2、0.2、0.6；`failed` 为 A4→D4（`440` 在 0 秒长 0.45，`293.7` 在 0.25 秒长 0.9），`wave: "triangle"`。
  - 每个音符：基音加两个泛音（2 倍与 3 倍频，增益为基音的 0.35 与 0.12），各自一个增益节点：从 0.0001 起音 8 毫秒到峰值，再指数衰减到 0.0001；基音峰值取 `0.5 * soundVolume()`（叠加估算峰值不超过 0.9）。全部汇到一个主增益节点再接 `ctx.destination`。
  - `playChime`：按「接口」的返回语义；上下文不是 `running` 时调 `resume()`，成功后再排入，但本次返回 `false`。
  - 串行播放：模块级 `chimeBusyUntil`（上下文时间）与 `chimeQueue`；空闲就立刻排程并把 `chimeBusyUntil` 推到本次结束，否则入队（上限 2），用 `setTimeout` 在当前音结束后排程队首。
  - 解锁监听：`document.addEventListener("pointerup", unlockAudio)` 与 `"keydown"`（`unlockAudio` 自身幂等）。
  - `audioHint()`：`ensureAudio()` 为 `null` 给不支持；状态不是 `running` 给点一下页面的提示；否则空串。
  - 任何一步抛异常都当作没播：`playChime` 内部包 `try`。

- [ ] **步骤 7：运行，确认通过**

  运行：`node --test --test-name-pattern="提示音" tests/test_frontend_controls.js`
  预期：三个新测试通过。

## 任务 2：接入提醒

**文件：**
- 修改：`templates/index.html`（`maybeNotify`、`updateNotifyBtn`、`notifybtn` 的点击处理）
- 测试：`tests/test_frontend_controls.js`

**接口（消费）：**任务 1 的 `playChime(kind)`、`unlockAudio()`。

- [ ] **步骤 1：写失败测试「提示音：页面可见与隐藏都播，隐藏时的通知在播出后才静音」**

  夹具同「站内提示」测试：假 `Notification` 额外记录 `opts.silent`；`fakeAudio` 且 `running = true`。
  断言（`store.notify = '1'`，`view.session = "a"`）：
  - 可见、会话 `b` 的长回合：`calls` 里有 `freq` 1046.5，`created.length` 仍为 0。
  - 可见、正开着的会话 `a`：新发的 `gainNode` 数不增加。
  - 可见、短回合（`duration: 5`）与 5 秒冷却内的重复：不增加。
  - `store.notify = '0'`：不增加。
  - 恢复 `notify`，`document.hidden = true`，会话 `a` 的长回合：播了，`created` 最后一条的 `silent` 为 `true`。
  - 新夹具里 `running = false`、`resumeRun = false`，隐藏时长回合：`created` 最后一条的 `silent` 为假值。

- [ ] **步骤 2：运行，确认失败**

  运行：`node --test --test-name-pattern="通知在播出后才静音" tests/test_frontend_controls.js`
  预期：失败（可见时没有播）。

- [ ] **步骤 3：实现**

  - `maybeNotify`：可见分支在 `pushToast` 之后调用 `playChime(kind)`；隐藏分支先 `const sounded = playChime(kind)`，再把 `silent: sounded` 加进 `new Notification` 的选项。
  - 🔔 点击处理的两个分支开头都调用 `unlockAudio()`（在用户手势里）。
  - `updateNotifyBtn` 的三段 title：把「站内提示」改成「站内提示与提示音」。

- [ ] **步骤 4：运行，确认通过**

  运行：`node --test --test-name-pattern="提示音|站内提示|提醒开关" tests/test_frontend_controls.js`
  预期：全部通过（含既有三个测试）。

## 任务 3：系统浮层与回归

**文件：**
- 修改：`templates/index.html`（`sysPopHtml`、`#syspop` 的 `change` 与 `click` 处理）
- 修改：`CLAUDE.md`（「通知与连接健康」一段）
- 测试：`tests/test_frontend_controls.js`

**接口（消费）：**任务 1 的 `playChime`、`audioHint()`、`soundOn()`、`soundVolume()`。

- [ ] **步骤 1：写失败测试「系统浮层：提示音开关、音量与试听」**

  断言：
  - `b.run('soundSettingsHtml()')` 含 `id="notifysound"`、`id="notifyvol"` 与三个 `data-chime="reply|approval|failed"`；`store.notify_sound = '0'` 时 `notifysound` 不带 `checked`。
  - `b.run('sysPopHtml({cpu_percent: 0})')` 含 `id="notifysound"`。
  - `b.node('syspop').dispatchEvent({type:'change', target:{id:'notifysound', checked:false}})` 后 `store.notify_sound` 为 `'0'`；`{id:'notifyvol', value:'low'}` 后 `store.notify_volume` 为 `'low'`。
  - `running = true` 且 `store.notify_sound = '0'`、`store.notify = '0'`：点 `data-chime="approval"`（`target.closest` 只对该选择器返回 `{dataset:{chime:'approval'}}`）后 `calls` 里有 `freq` 1318.5。
  - `running = false` 时 `soundSettingsHtml()` 含「点一下页面或按试听以启用提示音」。

- [ ] **步骤 2：运行，确认失败**

  运行：`node --test --test-name-pattern="系统浮层：提示音" tests/test_frontend_controls.js`
  预期：失败（`soundSettingsHtml` 未定义）。

- [ ] **步骤 3：实现**

  - `soundSettingsHtml()`：一行 `.systimer`，含提示音开关、音量下拉（低 / 中 / 高，按 `soundVolume()` 对应值选中）、三个「试听…」按钮（`data-chime`），末尾 `audioHint()` 非空时输出一行 `.mut` 提示；插在 `sysPopHtml` 的 `notifyFilterHtml()` 之后。
  - `#syspop` 的 `change`：`notifysound` 写 `notify_sound`（`"1"` / `"0"`），`notifyvol` 写 `notify_volume`。
  - `#syspop` 的 `click`：`[data-chime]` 先 `unlockAudio()` 再 `playChime(kind, true)`，处理后 `return`（放在残留进程分支之前）。
  - `CLAUDE.md`「通知与连接健康」补一句：三类提醒在页面开着时播放 Web Audio 合成的提示音（可见与隐藏都响；隐藏时的浏览器通知在播出后带 `silent`）；「系统」浮层有提示音开关、音量（低/中/高）与试听；浏览器要求页面上有过点击或按键才出声，刷新后未点击时隐藏通知保留系统声音。

- [ ] **步骤 4：集中回归**

  运行：`node --test tests/test_frontend_controls.js`，然后
  `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
  预期：全部通过。

- [ ] **步骤 5：真实浏览器核对（不提交脚本）**

  用系统 Chrome 打开 http://127.0.0.1:8765（`_tmp/` 下的 playwright 脚本，`channel: 'chrome'`）：点一下页面后 `audioCtx.state` 为 `running`，`playChime('reply', true)` 返回 `true`，页面无 JS 错误；「系统」浮层展开后能看到提示音一行。声音效果本身由用户试听确认。

- [ ] **步骤 6：把与计划的偏差回写到本文件顶部**
