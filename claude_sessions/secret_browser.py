"""浏览器事件投影：把要发给网页的会话展示数据先打码。

只处理展示副本：原始转录、CLI/model 输入、审批回写的 ``updatedInput`` 和
webhook 源事件都不改。流式文本（``turn_delta`` / ``stream_part`` /
``tool_output`` 的 ``text``）在 Hosted 与 ToolTaskTracker 里已经按连续输入打码，
这里不按截断后的尾巴重跑一次正则，避免把已安全的前缀重新误判。
"""
from .secret_display import HIDDEN_TEXT, mask_text

# 文本在产生侧已经打码的事件：顶层的 text 字段不再重复处理
PRE_MASKED_TEXT_KINDS = frozenset({"turn_delta", "stream_part", "tool_output"})
# 只在浏览器投影里出现的交互事件：机器用的 tool_input 不回流给网页
_INTERACTION_KINDS = frozenset({"interaction_pending", "interaction_resolved"})


def browser_event(kind, data):
    """返回事件的浏览器安全副本；无法打码时用固定提示代替，绝不退回原文。"""
    if not isinstance(data, dict):
        return data
    if kind in _INTERACTION_KINDS:
        return browser_interaction(data)
    if kind in PRE_MASKED_TEXT_KINDS:
        return {key: (item if key == "text" else _mask_tree(item))
                for key, item in data.items()}
    return _mask_tree(data)


def browser_interaction(data):
    """审批 / 提问卡的浏览器版本：正文打码、去掉原始工具输入、问题按序号作答。"""
    if not isinstance(data, dict):
        return data
    try:
        out = _mask_tree(data, drop=("tool_input",))
    except Exception:
        # 打码失败时宁可整卡不可读也不能放出原值
        out = {"id": data.get("id"), "kind": data.get("kind"),
               "state": data.get("state"), "session_id": data.get("session_id"),
               "hosted_id": data.get("hosted_id"),
               "tool_name": HIDDEN_TEXT, "reason": HIDDEN_TEXT,
               "created_at": data.get("created_at"),
               "resolved_at": data.get("resolved_at"),
               "allow_always": False,
               "preview": {"kind": "text", "text": HIDDEN_TEXT,
                           "unavailable": True}}
        if data.get("kind") == "choice":
            out["questions"] = []
            out["answers_indexed"] = True
        return out
    if out.get("kind") == "choice":
        # 显示文本可能已打码——网页提交序号，服务端按原始问题还原答案
        out["answers_indexed"] = True
    return out


def _mask_tree(value, *, drop=()):
    if isinstance(value, dict):
        return {key: _mask_tree(item, drop=drop)
                for key, item in value.items() if key not in drop}
    if isinstance(value, list):
        return [_mask_tree(item, drop=drop) for item in value]
    if isinstance(value, str):
        return mask_text(value)
    return value