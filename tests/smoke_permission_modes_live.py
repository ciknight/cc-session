#!/usr/bin/env python3
"""真实 CLI 的只读规划 / 自动改文件 / 在线切换冒烟（默认跳过，会产生模型调用）。

用法:
    CLAUDE_SESSIONS_SMOKE=1 uv run python tests/smoke_permission_modes_live.py

流程:
  1. 以"只读规划"托管一个新会话，让模型先提交计划。计划审批（ExitPlanMode）应到达网页
     这一侧；批准后回合正常跑完，命令行上报退出规划（system/status），档位同步成命令行的
     常规模式并发出 hosted_approval。
  2. 在线切到"自动改文件"，让模型写一个文件，回合正常完成。
  3. 在线切回"询问"。
  期间核对在跑回合的登记：开始执行时登记，回合从命令行拿到终态时销掉。

前提:
  - claude CLI 已登录，且当前环境允许调用模型。
  - 使用临时目录作为 cwd；审批偏好与回合登记也放在临时目录，不动用户的真实配置。
  - 脚本结束时删除该会话的转录文件。
  - 命令行回到哪个常规模式取决于用户自己的设置：启动时带了 --permission-mode plan，
    批准计划后回到 default（对应"询问"）；用户全局放行时也可能上报 bypassPermissions
    （对应"全部允许"），两者都算通过。

退出码:
  0  全部核对通过
  2  没有出现预期的交互（模型没有提交计划，或上游不可用）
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
from claude_sessions import hosted, turn_ledger, util  # noqa: E402
from session_preferences import ApprovalPreferences  # noqa: E402

TERMINAL = ("done", "failed", "cancelled")

PLAN_PROMPT = (
    "You are in plan mode. First present a plan by calling ExitPlanMode and wait for approval; "
    "do not create any file before it is approved. The plan: create a file named hello.txt "
    "containing the single word hi. After the plan is approved, create the file with the Write "
    "tool and reply with exactly DONE."
)
EDIT_PROMPT = (
    "Create a file named notes.md containing the single word hello using the Write tool, then "
    "reply with exactly DONE."
)


def wait_for(cond, timeout, interval=0.2):
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(interval)
    return None


def finished_job(mon, job_id, timeout):
    def done():
        job = mon.jobs.get(job_id) or {}
        return job if job.get("status") in TERMINAL else None
    return wait_for(done, timeout)


def cleanup_session(sid):
    """只删除本次冒烟创建的会话转录、任务目录与清空后的项目目录。"""
    if not sid:
        return
    projects = monitor.CLAUDE_DIR / "projects"
    for path in projects.glob(f"*/*{sid}.jsonl"):
        try:
            if path.stem == sid:
                print(f"[smoke] 删除转录 {path}")
                parent = path.parent
                path.unlink()
                # 冒烟用的临时项目目录清空后一并摘掉，免得在看板侧栏留下一个空项目。
                # 命令行会在下面建 memory/ 之类的空目录：只摘空目录，有文件的一律不动
                for child in sorted(parent.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                    try:
                        child.rmdir()
                    except OSError:
                        pass
                try:
                    parent.rmdir()
                except OSError:
                    pass
        except OSError as exc:
            print(f"[smoke] 删除转录失败: {exc}")
    tasks = monitor.CLAUDE_DIR / "tasks" / sid
    if tasks.is_dir():
        shutil.rmtree(tasks, ignore_errors=True)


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
    plan_files = []

    def check(ok, label, detail=""):
        nonlocal passed
        passed = passed and bool(ok)
        print(f"[smoke] {'通过' if ok else '失败'}: {label}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    try:
        print(f"[smoke] cwd={cwd} claude={mon.claude_bin}")
        # 1. 只读规划
        code, resp = mon.host_session(cwd, None, PLAN_PROMPT, approval="plan")
        print(f"[smoke] host_session -> {code} {resp}")
        if code != 202:
            return 1
        host = mon.hosted.get(resp.get("hosted_id"))
        sid = host.session_id
        events = []          # 托管进程发出的档位变化（hosted_approval）
        emit = host._emit_session_event
        host._emit_session_event = (
            lambda kind, data, transient=False: (events.append(dict(data or {}))
                                                 if kind == "hosted_approval" else None,
                                                 emit(kind, data, transient)))
        job_id = resp.get("job_id")

        check(host.owned_cli_mode == "plan", "启动时服务自己追加了 --permission-mode plan")
        wait_for(lambda: host.cli_permission_mode == "plan", 60)
        check(host.cli_permission_mode == "plan", "命令行 init 上报的权限模式是 plan",
              f"permission_mode={host.cli_permission_mode}")
        registered = wait_for(lambda: mon.turn_ledger.get(sid), 60)
        check(bool(registered), "回合开始执行时登记在跑的回合",
              f"record={registered}")

        pending = wait_for(
            lambda: [i for i in mon.pending_interactions(sid) if i.get("kind") == "plan"], 150)
        if not pending:
            job = mon.jobs.get(job_id, {})
            print(f"[smoke] 150 秒内没有收到计划审批。job={job}")
            retry = host.info().get("last_api_retry")
            if retry:
                print(f"[smoke] 上游正在重试（模型服务不可用？）: {retry}")
            return 2
        inter = pending[0]
        print(f"[smoke] 收到计划审批: tool={inter['tool_name']} preview={inter['preview'].get('kind')}")
        # 规划模式下命令行会把计划写进 ~/.claude/plans/，结束时一并删掉。
        # pending_interactions 现在只回浏览器投影（不含 tool_input），
        # 冒烟脚本从内部交互对象取原控制数据。
        raw = mon.interactions.get(inter["id"])
        plan_file = (getattr(raw, "tool_input", None) or {}).get("planFilePath")
        if plan_file:
            plan_files.append(plan_file)
        code, body = mon.respond_interaction(inter["id"], {"behavior": "allow"})
        print(f"[smoke] 批准计划 -> {code} state={body.get('state')}")
        if code != 200:
            return 1

        job = finished_job(mon, job_id, 300)
        if not job:
            print("[smoke] 回合未在 300 秒内结束")
            return 1
        print(f"[smoke] job={job.get('status')} "
              f"result={monitor.clip(job.get('result') or job.get('error') or '', 200)!r}")
        check(job.get("status") == "done", "批准计划后回合正常完成")
        check(host.approval in ("ask", "full"),
              "批准计划后档位同步成命令行的常规模式",
              f"approval={host.approval} permission_mode={host.cli_permission_mode}")
        check(hosted.APPROVAL_OF_CLI_MODE.get(host.cli_permission_mode) == host.approval,
              "档位与命令行上报的权限模式对应",
              f"approval={host.approval} permission_mode={host.cli_permission_mode}")
        check(any(data.get("previous") == "plan" and data.get("approval") == host.approval
                  for data in events),
              "发出了 hosted_approval 事件", f"events={events}")
        check(host.owned_cli_mode is None, "命令行离开规划后不再有服务自己设的模式")
        check(mon.turn_ledger.get(sid) is None, "回合结束后在跑登记销掉",
              f"record={mon.turn_ledger.get(sid)}")

        # 2. 自动改文件
        code, body = mon.set_approval(sid, "acceptEdits")
        check(code == 200 and host.approval == "acceptEdits", "在线切到自动改文件",
              f"code={code} approval={host.approval}")
        code, resp = mon.send_message(sid, EDIT_PROMPT, force=True)
        print(f"[smoke] send_message -> {code} {resp}")
        if code != 202:
            return 1
        job = finished_job(mon, resp.get("job_id"), 300)
        if not job:
            print("[smoke] 回合未在 300 秒内结束")
            return 1
        print(f"[smoke] job={job.get('status')} "
              f"result={monitor.clip(job.get('result') or job.get('error') or '', 200)!r}")
        check(job.get("status") == "done" and (Path(cwd) / "notes.md").is_file(),
              "自动改文件档位下写文件的回合正常完成")
        wait_for(lambda: host.cli_permission_mode == "acceptEdits", 30)
        check(host.cli_permission_mode == "acceptEdits", "命令行上报的权限模式是 acceptEdits",
              f"permission_mode={host.cli_permission_mode}")

        # 3. 切回询问
        code, body = mon.set_approval(sid, "ask")
        check(code == 200 and host.approval == "ask", "在线切回询问",
              f"code={code} approval={host.approval}")
        wait_for(lambda: host.cli_permission_mode == "default", 30)
        check(host.cli_permission_mode == "default" and host.owned_cli_mode is None,
              "切回询问时命令行回到 default", f"permission_mode={host.cli_permission_mode}")
        return 0 if passed else 1
    finally:
        if host:
            host.stop(kill=True)
        cleanup_session(sid)
        for name in plan_files:
            try:
                Path(name).unlink()
                print(f"[smoke] 删除计划文件 {name}")
            except OSError:
                pass
        shutil.rmtree(cwd, ignore_errors=True)
        shutil.rmtree(state, ignore_errors=True)
        print("[smoke] 通过" if passed else "[smoke] 有核对项失败")


if __name__ == "__main__":
    sys.exit(main())
