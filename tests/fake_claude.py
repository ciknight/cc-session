"""测试专用 stream-json 进程，不连接模型服务。"""
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

# 服务用 UTF-8 写 stdin（与真实命令行一致）；Windows 中文系统的默认代码页是 GBK，
# 不重设的话中文消息会被读成乱码
sys.stdin.reconfigure(encoding="utf-8", errors="replace")

model = None
effort = "medium"          # get_settings 的 applied.effort；--effort 或 apply_flag_settings 可改
cli_mode = "default"       # --permission-mode <x>：命令行当前实际生效的权限模式
args = sys.argv[1:]
for i, arg in enumerate(args):
    if arg == "--model" and i + 1 < len(args):
        model = args[i + 1]
    elif arg.startswith("--model="):
        model = arg.split("=", 1)[1]
    elif arg == "--effort" and i + 1 < len(args):
        effort = args[i + 1] if args[i + 1] in ("low", "medium", "high", "xhigh", "max") else "medium"
    elif arg.startswith("--effort="):
        value = arg.split("=", 1)[1]
        effort = value if value in ("low", "medium", "high", "xhigh", "max") else "medium"
    elif arg == "--permission-mode" and i + 1 < len(args):
        cli_mode = args[i + 1]
    elif arg.startswith("--permission-mode="):
        cli_mode = arg.split("=", 1)[1]

_write_lock = threading.Lock()
pending_permission_uuid = None
pending_permission_text = None   # 等待审批的那条消息：计划被批准后命令行会退出规划模式
pending_request_id = None       # 等待审批的那条请求的 id：只有排队模式下每条请求会换新
request_seq = 0
pending_interrupt_uuid = None
cancelled = set()
fast_opt_in = False        # apply_flag_settings 注入的 fastMode opt-in
fast_on = False            # /fast 的会话级开关
turn_busy = threading.Event()   # 有回合进行中：/fast 等它结束（模拟 CLI 命令队列）
# 排队模式（FAKE_QUEUE=1）：像真实命令行那样一次只执行一条消息，前一条没有终态，
# 后一条不发 queued / started。审批响应、中断要及时送到，所以主线程只读 stdin，
# 回合交给单独的线程按提交顺序执行；turn_busy 从回合开始一直立到终态帧。
# 不设时在主线程里逐条同步处理，行为与原来一致。
QUEUE = os.environ.get("FAKE_QUEUE") == "1"
_inbox = queue.Queue()
active_uuid = None                # 排队模式下正在执行的回合
turn_idle = threading.Condition()   # 排队模式：turn_busy 清掉时在这里放行下一条
# 续跑提示（core.RESUME_PROMPT 的开头）：当成还在干的活，回合要一会儿才完成
RESUME_PREFIX = "上一轮在服务重启时被打断"


def emit(obj):
    with _write_lock:
        print(json.dumps(obj), flush=True)


def emit_status():
    """命令行的 system/status 帧：带当前 permissionMode（status 为 null）。"""
    emit({"type": "system", "subtype": "status", "status": None, "permissionMode": cli_mode})


def end_turn(uuid, state):
    """发回合的终态帧；排队模式下，当前回合的终态放行排在后面的消息。

    只认当前回合：别的线程可能送来旧回合的终态——重复中断时残留的
    pending_interrupt_uuid 还指着之前那条慢回合，会对它再发一次 cancelled，
    那时下一条正在执行，不能清它的 turn_busy。
    """
    emit({"type": "command_lifecycle", "command_uuid": uuid, "state": state})
    if QUEUE:
        with turn_idle:
            if uuid == active_uuid:
                turn_busy.clear()
                turn_idle.notify_all()


def complete(uuid, text):
    result = {"type": "result", "session_id": "fake-session", "result": text}
    if fast_on:
        # 真实 CLI 在 result 帧附带当前 fast 状态（thin client 靠它同步）
        result["fast_mode_state"] = "on"
    emit(result)
    end_turn(uuid, "completed")


def turn_seconds(text):
    """长回合持续多久：slow 稍作停留，续跑提示一会儿，interrupt-me 等人来打断。"""
    if text == "slow":
        return 0.15
    return 1.0 if text.startswith(RESUME_PREFIX) else 5


def slow_turn(uuid, text):
    turn_busy.set()
    try:
        time.sleep(turn_seconds(text))
        if uuid not in cancelled:
            complete(uuid, str(model) + ":" + text)
    finally:
        if not QUEUE:
            # 排队模式下 busy 由终态帧清（complete 或中断的 cancelled）：被中断的回合
            # 在这里醒来之前下一条早已开始，再清一次会把它误放行
            turn_busy.clear()


def ask_permission(uuid, text, request):
    """发一条 can_use_tool 请求：等审批期间这一回合不结束，批准后命令行才完成它。"""
    global pending_permission_uuid, pending_permission_text, pending_request_id, request_seq
    request_seq += 1
    # 服务按 request_id 去重，上一条的交互要等响应写完才销掉：排队模式下每条请求换新 id
    pending_request_id = f"req-{request_seq}" if QUEUE else "req-1"
    pending_permission_uuid = uuid
    pending_permission_text = text
    emit({"type": "control_request", "request_id": pending_request_id, "request": request})


def handle_user(obj):
    """一条用户消息就是一个回合：init、queued、started，再按消息内容行事。"""
    global cli_mode, fast_on, fast_opt_in, pending_interrupt_uuid
    init = {"type": "system", "subtype": "init", "session_id": "fake-session",
            "model": model or "fake-default-model",
            "permissionMode": cli_mode,
            "slash_commands": ["/compact", "model", "/review", "/model", "/fast"]}
    if fast_on:
        init["fast_mode_state"] = "on"
    elif not fast_opt_in:
        # 模拟真实 CLI：SDK 模式未 opt-in 时每回合都报 sdk_opt_in_required
        init["fast_mode_state"] = "off"
        init["fast_mode_disabled_reason"] = "sdk_opt_in_required"
    else:
        init["fast_mode_state"] = "off"
    emit(init)
    text = obj["message"]["content"]
    uuid = obj.get("uuid")
    # 真实 CLI 会先发 queued，再发 started
    emit({"type": "command_lifecycle", "command_uuid": uuid, "state": "queued"})
    emit({"type": "command_lifecycle", "command_uuid": uuid, "state": "started"})
    if text.startswith("status:"):
        # 命令行自己换了权限模式：发一帧 system/status，随后照常完成这一轮
        cli_mode = text.split(":", 1)[1]
        emit_status()
    if text in ("/fast on", "/fast off"):
        # 复现真实行为：忙时命令先进 CLI 队列，等当前回合结束才执行；
        # 无 opt-in 时 /fast 被拒（result 仍带状态帧）；/fast off 顺带
        # 清掉 opt-in；result 带 fast_mode_state。排队模式下轮到它执行时
        # 上一条已经结束，不必再等（这时 turn_busy 立着的是它自己这一轮）
        deadline = time.time() + 30
        while not QUEUE and turn_busy.is_set() and time.time() < deadline:
            time.sleep(0.02)
        want = text.endswith("on")
        result = {"type": "result", "session_id": "fake-session",
                  "fast_mode_state": "off"}
        if want and not fast_opt_in:
            result["result"] = ("Fast mode unavailable: Fast mode is not "
                                "available in the Agent SDK")
            result["fast_mode_disabled_reason"] = "sdk_opt_in_required"
        else:
            fast_on = want
            if not want:
                fast_opt_in = False
            result["result"] = "Fast mode ON" if want else "Fast mode OFF"
            if want:
                result["fast_mode_state"] = "on"
        emit(result)
        end_turn(uuid, "completed")
    elif text.startswith("permission"):
        ask_permission(uuid, text, {
            "subtype": "can_use_tool", "tool_name": "Edit", "tool_use_id": "tool-1",
            "input": {"file_path": "/tmp/a", "old_string": "old", "new_string": "new"},
            "permission_suggestions": [{"type": "addRules", "behavior": "allow",
                                        "destination": "session",
                                        "rules": [{"toolName": "Edit"}]}],
            "decision_reason": "writes a file"})
    elif text == "ask":
        # AskUserQuestion 的 can_use_tool 兜底路径（PreToolUse hook 未生效时）
        ask_permission(uuid, text, {
            "subtype": "can_use_tool", "tool_name": "AskUserQuestion",
            "tool_use_id": "ask-1",
            "input": {"questions": [
                {"question": "Q1", "options": [{"label": "A"}, {"label": "B"}]}]},
            "permission_suggestions": [],
            "decision_reason": "asks the user"})
    elif text == "plan":
        ask_permission(uuid, text, {
            "subtype": "can_use_tool", "tool_name": "ExitPlanMode",
            "tool_use_id": "plan-1",
            "input": {"plan": "# Plan\nDo the thing"},
            "permission_suggestions": []})
    elif text == "api-retry":
        emit({"type": "system", "subtype": "api_retry", "attempt": 1,
              "max_retries": 10, "error_status": 503,
              "error": "server_error"})
        complete(uuid, "retried-ok")
    elif text == "lifecycle-first":
        end_turn(uuid, "completed")

        def late_result():
            time.sleep(0.05)
            emit({"type": "result", "session_id": "fake-session",
                  "result": "lifecycle-first"})
        threading.Thread(target=late_result, daemon=True).start()
    elif text == "stream":
        for chunk in ("你", "好", "世界"):
            emit({"type": "stream_event", "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": chunk}}})
        complete(uuid, "stream-done")
    elif text == "stream-parts":
        emit({"type": "stream_event", "event": {
            "type": "message_start", "message": {"id": "msg-fake"}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "thinking", "thinking": ""}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "想一想"}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_stop", "index": 0}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu-fake",
                              "name": "Bash", "input": {}}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta",
                      "partial_json": '{"command": "echo hi"}'}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_stop", "index": 1}})
        complete(uuid, "stream-parts-done")
    elif text == "task-output":
        # 复现真实命令行：先发工具调用的流式帧，再发 task_started；命令执行期间 stdout
        # 没有任何输出帧，输出实时写进 <FAKE_TASKS_ROOT>/proj-hash/fake-session/tasks/
        # task-1.output，结束时发 task_notification
        emit({"type": "stream_event", "event": {
            "type": "message_start", "message": {"id": "msg-task"}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_task",
                              "name": "Bash", "input": {}}}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta",
                      "partial_json": '{"command": "for i in 1 2 3; do echo line $i; '
                                      'sleep 0.3; done", "description": "每 0.3 秒打一行"}'}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        emit({"type": "system", "subtype": "task_started", "task_id": "task-1",
              "tool_use_id": "toolu_task", "description": "每 0.3 秒打一行",
              "is_backgrounded": False, "task_type": "local_bash"})
        tasks_root = os.environ.get("FAKE_TASKS_ROOT")
        if tasks_root:
            folder = Path(tasks_root) / "proj-hash" / "fake-session" / "tasks"
            folder.mkdir(parents=True, exist_ok=True)
            for n in (1, 2, 3):
                with open(folder / "task-1.output", "ab") as stream:
                    stream.write(f"line {n}\n".encode("utf-8"))
                time.sleep(0.3)
        emit({"type": "system", "subtype": "task_notification", "task_id": "task-1",
              "tool_use_id": "toolu_task", "status": "completed",
              "output_file": "", "duration_ms": 900})
        complete(uuid, "task-output-done")
    elif text in ("slow", "interrupt-me") or text.startswith(RESUME_PREFIX):
        pending_interrupt_uuid = uuid
        threading.Thread(target=slow_turn, args=(uuid, text), daemon=True).start()
    else:
        complete(uuid, str(model) + ":" + text)


def _turn_worker():
    """排队模式：按提交顺序执行回合；上一条没有终态（turn_busy 还立着）就不开始下一条。"""
    global active_uuid
    while True:
        obj = _inbox.get()
        with turn_idle:
            while turn_busy.is_set():
                turn_idle.wait()
            active_uuid = obj.get("uuid")
            turn_busy.set()
        handle_user(obj)


if QUEUE:
    threading.Thread(target=_turn_worker, daemon=True).start()

for line in sys.stdin:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        continue
    typ = obj.get("type")
    if typ == "control_request":
        request = obj.get("request") or {}
        subtype = request.get("subtype")
        reply = {}
        if subtype == "set_model":
            value = request.get("model")
            if value == "timeout":
                continue
            if value == "reject":
                emit({"type": "control_response", "response": {
                    "subtype": "error", "request_id": obj["request_id"],
                    "error": "模型不可用"}})
                continue
            model = value
        elif subtype == "apply_flag_settings":
            settings = request.get("settings") or {}
            if settings.get("fastMode") is True:
                fast_opt_in = True
            if "effortLevel" in settings:
                value = settings.get("effortLevel")
                effort = value if value in ("low", "medium", "high", "xhigh", "max") else "medium"
        elif subtype == "get_settings":
            mode = os.environ.get("FAKE_GET_SETTINGS")
            if mode == "ignore":
                continue
            if mode == "error":
                emit({"type": "control_response", "response": {
                    "subtype": "error", "request_id": obj["request_id"],
                    "error": "unsupported get_settings"}})
                continue
            reply = {"effective": {},
                     "applied": {"model": model or "fake-default-model", "effort": effort}}
        elif subtype == "set_permission_mode":
            # 真实 CLI 的响应是 {"mode": <生效的模式>}；之后还会发一帧 system/status
            cli_mode = request.get("mode")
            reply = {"mode": cli_mode}
        elif subtype == "interrupt":
            uuid = pending_interrupt_uuid
            if uuid:
                cancelled.add(uuid)
                end_turn(uuid, "cancelled")
        emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": obj["request_id"], "response": reply}})
        if subtype == "set_permission_mode":
            emit_status()
    elif typ == "control_response":
        response = obj.get("response") or {}
        # 排队模式下每条请求的 id 不同，按 id 认领；不排队时固定是 req-1
        if response.get("request_id") == (pending_request_id if QUEUE else "req-1"):
            decision = (response.get("response") or {}).get("behavior")
            uuid, pending_permission_uuid = pending_permission_uuid, None
            plan_approved = decision == "allow" and pending_permission_text == "plan"
            pending_permission_text = None
            if plan_approved:
                # 复现真实命令行：计划被批准后退出规划模式，先上报回到常规模式再完成回合
                cli_mode = "default"
                emit_status()
            complete(uuid, "decision:" + str(decision))
    elif typ == "user":
        if QUEUE:
            _inbox.put(obj)       # 排队：等上一条有了终态再开始
        else:
            handle_user(obj)
