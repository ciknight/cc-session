#!/usr/bin/env python3
"""真实 CLI 的实时命令输出冒烟（默认跳过，会产生模型调用）。

用法:
    CLAUDE_SESSIONS_SMOKE=1 uv run python tests/smoke_tool_output_live.py

流程:
  以"全部允许"托管一个新会话，让模型用 Bash 工具在前台跑一条每 4 秒打一行的命令。
  命令执行期间服务跟着输出文件读，应发出累计末尾逐步增长的 tool_output 事件，结束时有
  带 done 的那一条。同时核对托管子进程的环境里带上了 CLAUDE_CODE_GIT_BASH_PATH
  （命令行因此提供 Bash 工具）。

前提:
  - claude CLI 已登录，且当前环境允许调用模型。
  - 使用临时目录作为 cwd；审批偏好与回合登记也放临时目录，不动用户的真实配置。
  - 脚本结束时删除本次会话的转录、任务输出目录与清空后的项目目录。

退出码:
  0  全部核对通过
  2  模型没有跑 Bash（回合结束却没有一条输出事件）
  1  其他失败
"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import monitor  # noqa: E402
from claude_sessions import turn_ledger, util  # noqa: E402
from session_preferences import ApprovalPreferences  # noqa: E402

TERMINAL = ("done", "failed", "cancelled")
PROMPT = (
    "Use the Bash tool to run exactly this command in the foreground (do not run it in the "
    "background, do not use PowerShell): for i in 1 2 3 4 5 6 7 8; do echo line $i; sleep 4; done . "
    "After the command finishes, reply with exactly DONE."
)


def wait_for(cond, timeout, interval=0.2):
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(interval)
    return None


def cleanup_session(sid):
    """只删除本次冒烟创建的会话转录、任务目录、命令行临时目录与清空后的项目目录。"""
    if not sid:
        return
    projects = monitor.CLAUDE_DIR / "projects"
    for path in projects.glob(f"*/*{sid}.jsonl"):
        try:
            if path.stem == sid:
                print(f"[smoke] 删除转录 {path}")
                parent = path.parent
                path.unlink()
                # 命令行会在下面建 memory/ 之类的空目录：只摘空目录，有文件的一律不动
                for child in sorted(parent.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                    try:
                        child.rmdir()
                    except OSError:
                        pass
                parent.rmdir()
        except OSError as exc:
            print(f"[smoke] 删除转录失败: {exc}")
    for folder in (monitor.CLAUDE_DIR / "tasks" / sid,
                   Path(tempfile.gettempdir()) / "claude"):
        if not folder.is_dir():
            continue
        targets = [folder] if folder.name == sid else list(folder.glob(f"*/{sid}"))
        for target in targets:
            shutil.rmtree(target, ignore_errors=True)


def main():
    if os.environ.get("CLAUDE_SESSIONS_SMOKE") != "1":
        print("跳过：设置 CLAUDE_SESSIONS_SMOKE=1 才会执行真实模型冒烟测试")
        return 0

    cwd = tempfile.mkdtemp(prefix="claude-sessions-smoke-")
    state = tempfile.mkdtemp(prefix="claude-sessions-smoke-state-")
    mon = monitor.Monitor(stale_after=600, permission_timeout=180)
    mon.claude_bin = util.resolve_claude_bin("claude")
    mon.approvals = ApprovalPreferences(Path(state) / "approvals.json")
    mon.turn_ledger = turn_ledger.TurnLedger(Path(state) / "hosted-turns.json")
    host = None
    sid = None
    passed = True
    events = []            # 托管进程发出的 tool_output（按到达顺序）
    live_seen = []         # 命令执行期间 info()["live_tasks"] 的取值

    def check(ok, label, detail=""):
        nonlocal passed
        passed = passed and bool(ok)
        print(f"[smoke] {'通过' if ok else '失败'}: {label}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    try:
        git_bash = util.child_env(cwd).get("CLAUDE_CODE_GIT_BASH_PATH")
        check(bool(git_bash) and Path(git_bash).is_file(),
              "托管子进程的环境带上了 Git Bash 路径", f"CLAUDE_CODE_GIT_BASH_PATH={git_bash}")
        code, resp = mon.host_session(cwd, None, PROMPT, approval="full")
        print(f"[smoke] host_session -> {code} {resp}")
        if code != 202:
            return 1
        host = mon.hosted[resp.get("hosted_id")]
        sid = host.session_id
        emit = host._emit_session_event
        started = time.time()

        def spy(kind, data, transient=False):
            if kind == "tool_output":
                events.append(dict(data or {}, _at=round(time.time() - started, 1)))
                live_seen.append(host.info().get("live_tasks"))
            return emit(kind, data, transient)
        host._emit_session_event = spy
        job_id = resp.get("job_id")

        job = wait_for(
            lambda: mon.jobs.get(job_id) if mon.jobs.get(job_id, {}).get("status") in TERMINAL else None,
            timeout=300)
        if not job:
            print("[smoke] 回合未在 300 秒内结束")
            return 1
        print(f"[smoke] job={job.get('status')} "
              f"result={monitor.clip(job.get('result') or job.get('error') or '', 200)!r}")
        for event in events:
            print(f"[smoke]   +{event['_at']:5.1f}s done={event.get('done')!s:5} "
                  f"lines={event.get('lines')} text={event.get('text')!r}")
        if not events:
            print("[smoke] 回合结束了却一条 tool_output 都没有：模型可能没有跑 Bash。")
            return 2

        check(len(events) >= 4, "命令执行期间持续发出 tool_output 事件", f"共 {len(events)} 条")
        lengths = [len(event.get("text") or "") for event in events]
        check(lengths == sorted(lengths), "累计末尾只增长不回退", f"长度 {lengths}")
        first = events[0]
        check((first.get("name"), first.get("job"), bool(first.get("input"))) == ("Bash", job_id, True),
              "第一条事件带着工具名、参数与所属回合",
              f"name={first.get('name')} job={first.get('job')} input={first.get('input')}")
        last = events[-1]
        final_text = last.get("text") or ""
        check(last.get("done") is True and "line 1" in final_text and "line 8" in final_text,
              "结束时有带 done 的事件，累计末尾里是完整输出",
              f"done={last.get('done')} status={last.get('status')} text={final_text[-40:]!r}")
        check(live_seen and set(live_seen) == {1}, "命令执行期间登记着 1 个在跑的命令",
              f"live_tasks={sorted(set(live_seen))}")
        check(host.live_outputs() == [], "命令结束后没有残留的实时输出")
        return 0 if passed else 1
    finally:
        if host:
            host.stop(kill=True)
        cleanup_session(sid)
        shutil.rmtree(cwd, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
        print("[smoke] 通过" if passed else "[smoke] 有核对项失败")


if __name__ == "__main__":
    sys.exit(main())
