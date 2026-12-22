import unittest
from types import SimpleNamespace
from unittest.mock import patch

from claude_sessions import http_api, util


class Preferences:
    def __init__(self, value=None):
        self.value = value

    def get(self, sid):
        return self.value


class ProjectPreferences:
    def __init__(self, record=None):
        self.record = record

    def get(self, cwd):
        return self.record


class FakeCCSwitch:
    def __init__(self, summaries=None, missing=(), status=None):
        self.summaries = summaries or {}
        self.missing = set(missing)
        self.status_payload = status
        self.status_calls = []
        self.active_calls = []

    def profile_summary(self, name):
        from cc_switch import SwitchError

        if name in self.missing or name not in self.summaries:
            raise SwitchError(404, "cc-switch profile 不存在")
        return self.summaries[name]

    def status(self, cwd=None):
        self.status_calls.append(cwd)
        if self.status_payload is None:
            raise AttributeError("status")
        return self.status_payload

    def active_profile(self, cwd=None):
        self.active_calls.append(cwd)
        if self.status_payload is None:
            raise AttributeError("active_profile")
        view = self.status_payload.get("global_view") or {}
        name = view.get("profile") if isinstance(view, dict) else None
        if isinstance(name, str) and name and name not in (
                "(modified)", "(mixed)", "(unknown)"):
            return name
        current = self.status_payload.get("current_profile")
        return current if isinstance(current, str) and current else None


def summary(name, model=None, effort=None):
    return {"name": name, "builtin": False, "model_options": [],
            "default_model": model, "default_effort": effort}


def make_hosted(alive=True, process_model="proc-model", retry=None):
    return SimpleNamespace(
        alive=lambda: alive,
        process_model=process_model,
        last_api_retry=retry,
    )


class ApiProjectionTests(unittest.TestCase):
    def test_active_model_prefers_running_hosted_process(self):
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted()},
                              preferences=Preferences("selected"))
        self.assertEqual(http_api.active_model(mon, "s", "recent"), "proc-model")

    def test_active_model_falls_back_to_selection_then_recent(self):
        mon = SimpleNamespace(hosted_by_sid={}, preferences=Preferences("selected"))
        self.assertEqual(http_api.active_model(mon, "s", "recent"), "selected")
        mon.preferences = Preferences(None)
        self.assertEqual(http_api.active_model(mon, "s", "recent"), "recent")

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
        mon.hosted_by_sid = {}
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
        mon.hosted_by_sid = {"s": host}
        host.applied_effort, host.applied_effort_known = "high", True
        self.assertEqual(http_api.default_effort_value(mon, "s"), ("low", True))
        mon.claude_args = []
        self.assertEqual(http_api.default_effort_value(mon, "s"), (None, False))

    def test_active_model_project_and_profile_layers(self):
        mon = SimpleNamespace(
            hosted_by_sid={"s": make_hosted(process_model=None)},
            preferences=Preferences(None),
            profiles=Preferences(None),
            project_cc=ProjectPreferences({"profile": "glm", "model": "proj-model"}),
            cc_switch=FakeCCSwitch({"glm": summary("glm", "glm-model"),
                                    "kimi": summary("kimi", "kimi-model")}),
        )
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "proj-model")
        mon.project_cc = ProjectPreferences({"profile": "glm", "model": None})
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "glm-model")
        # 会话覆盖的 profile 决定生效 profile 的默认模型
        mon.profiles = Preferences("kimi")
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "kimi-model")
        # 会话模型覆盖优先于项目/profile 默认
        mon.preferences = Preferences("selected")
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "selected")
        # 托管进程实际模型最高优先
        mon.hosted_by_sid = {"s": make_hosted(process_model="proc-model")}
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "proc-model")
        # 没有 profile/项目默认时回退最近回复模型
        mon.hosted_by_sid = {}
        mon.preferences = Preferences(None)
        mon.profiles = Preferences(None)
        mon.project_cc = ProjectPreferences(None)
        self.assertEqual(http_api.active_model(mon, "s", "recent", "/proj"), "recent")

    def test_default_model_value_project_profile_layers_and_override(self):
        mon = SimpleNamespace(
            hosted_by_sid={},
            preferences=Preferences(None),
            profiles=Preferences(None),
            project_cc=ProjectPreferences({"profile": "glm", "model": "proj-model"}),
            cc_switch=FakeCCSwitch({"glm": summary("glm", "glm-model")}),
            claude_args=["--model", "arg-model"],
        )
        detail = {"model": "recent", "cwd": "/proj"}
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "proj-model")
        mon.project_cc = ProjectPreferences({"profile": "glm", "model": None})
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "glm-model")
        # profile 缺失时不静默换别的配置，落到 hosted 观测与 claude_args
        mon.cc_switch = FakeCCSwitch({}, missing={"glm"})
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "arg-model")
        host = SimpleNamespace(alive=lambda: True, applied_model="applied", init_model=None)
        mon.hosted_by_sid = {"s": host}
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "applied")
        mon.claude_args = []
        mon.hosted_by_sid = {}
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "recent")
        # 会话模型覆盖时不看项目/profile/hosted 观测，按现有回退到 claude_args 或 None
        mon.preferences = Preferences("selected")
        self.assertIsNone(http_api.default_model_value(mon, "s", detail))
        mon.claude_args = ["--model", "arg-model"]
        self.assertEqual(http_api.default_model_value(mon, "s", detail), "arg-model")

    def test_default_effort_value_profile_project_layers(self):
        mon = SimpleNamespace(
            hosted_by_sid={},
            efforts=Preferences(None),
            profiles=Preferences(None),
            project_cc=ProjectPreferences({"profile": "glm", "model": None}),
            cc_switch=FakeCCSwitch({"glm": summary("glm", "glm-model", "high")}),
            claude_args=["--effort=low"],
        )
        self.assertEqual(http_api.default_effort_value(mon, "s", "/proj"), ("high", True))
        # 非法/缺失的 profile effort 忽略，回退 hosted 观测与 claude_args
        mon.cc_switch = FakeCCSwitch({"glm": summary("glm", "glm-model", "bogus")})
        self.assertEqual(http_api.default_effort_value(mon, "s", "/proj"), ("low", True))
        mon.cc_switch = FakeCCSwitch({}, missing={"glm"})
        host = SimpleNamespace(alive=lambda: True, applied_effort="medium",
                               applied_effort_known=True)
        mon.hosted_by_sid = {"s": host}
        self.assertEqual(http_api.default_effort_value(mon, "s", "/proj"), ("medium", True))
        # 会话显式档位优先，按现有规则跳过 profile/hosted 观测
        mon.efforts = Preferences("max")
        self.assertEqual(http_api.default_effort_value(mon, "s", "/proj"), ("low", True))
        mon.claude_args = []
        self.assertEqual(http_api.default_effort_value(mon, "s", "/proj"), (None, False))

    def test_cc_projection_reports_missing_profile_and_project_fields(self):
        mon = SimpleNamespace(
            profiles=Preferences("kimi"),
            project_cc=ProjectPreferences({"profile": "glm", "model": "proj-model"}),
            cc_switch=FakeCCSwitch({"glm": summary("glm", "glm-model", "high"),
                                    "kimi": summary("kimi", "kimi-model", "medium")}),
        )
        projection = http_api.cc_projection(mon, "s", "/proj")
        self.assertEqual(projection, {
            "selected_profile": "kimi",
            "effective_profile": "kimi",
            "effective_profile_missing": False,
            "project_profile": "glm",
            "project_model": "proj-model",
            "profile_default_model": "kimi-model",
            "profile_effort": "medium",
        })
        # 生效 profile 文件被删/不可读：标记缺失且不给出 profile 默认值
        mon.cc_switch = FakeCCSwitch({"glm": summary("glm", "glm-model", "high")},
                                     missing={"kimi"})
        projection = http_api.cc_projection(mon, "s", "/proj")
        self.assertEqual(projection["selected_profile"], "kimi")
        self.assertEqual(projection["effective_profile"], "kimi")
        self.assertTrue(projection["effective_profile_missing"])
        self.assertIsNone(projection["profile_default_model"])
        self.assertIsNone(projection["profile_effort"])
        # 没有会话覆盖时生效 profile 跟随项目默认；项目字段仍按项目根给出
        mon.profiles = Preferences(None)
        mon.cc_switch = FakeCCSwitch({"glm": summary("glm", "glm-model", "high")})
        projection = http_api.cc_projection(mon, "s", "/proj")
        self.assertEqual((projection["selected_profile"], projection["effective_profile"],
                          projection["effective_profile_missing"]),
                         (None, "glm", False))
        projection = http_api.cc_projection(mon, "s", None)
        self.assertIsNone(projection["effective_profile"])
        self.assertIsNone(projection["project_profile"])
        self.assertFalse(projection["effective_profile_missing"])

    def test_default_profile_name_prefers_project_then_active_cc_switch_profile(self):
        mon = SimpleNamespace(cc_switch=FakeCCSwitch(
            status={"global_view": {"profile": "glm"}, "current_profile": None}))
        self.assertEqual(http_api.default_profile_name(mon, "/proj", "proj-profile"), "proj-profile")
        self.assertEqual(mon.cc_switch.active_calls, [], "项目默认已设置时无需查询全局状态")
        self.assertEqual(http_api.default_profile_name(mon, "/proj", None), "glm")
        self.assertEqual(mon.cc_switch.active_calls, ["/proj"])
        self.assertEqual(mon.cc_switch.status_calls, [], "只走轻量读取，不调用完整 status")
        # 全局视图是合成标记时回退到 local 当前 profile；都没有则保持 None
        mon.cc_switch = FakeCCSwitch(
            status={"global_view": {"profile": "(mixed)"}, "current_profile": "local"})
        self.assertEqual(http_api.default_profile_name(mon, "/proj", None), "local")
        mon.cc_switch = FakeCCSwitch(status={"global_view": {"profile": "(unknown)"}})
        self.assertIsNone(http_api.default_profile_name(mon, "/proj", None))
        mon.cc_switch = FakeCCSwitch()
        self.assertIsNone(http_api.default_profile_name(mon, "/proj", None))

    def test_merge_hosted_retry_adds_normalized_error(self):
        retry = {"attempt": 2, "max_retries": 10, "error_status": 503,
                 "error": {"message": "upstream busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)},
                              preferences=Preferences())
        detail = {"last_turn_end_at": None, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1001):
            http_api.merge_hosted_retry(mon, "s", detail)
        err = detail["last_api_error"]
        self.assertEqual(err["ts"], 1000)
        self.assertEqual(err["retry_attempt"], 2)
        self.assertEqual(err["kind"], "server")
        self.assertIn("upstream busy", err["text"])

    def test_newer_transcript_error_wins(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)},
                              preferences=Preferences())
        detail = {"last_turn_end_at": None,
                  "last_api_error": {"ts": 1002, "text": "transcript"}}
        with patch.object(util, "now_ts", return_value=1003):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertEqual(detail["last_api_error"]["text"], "transcript")
        self.assertEqual(detail["last_api_error"]["ts"], 1002)

    def test_retry_after_turn_end_is_not_shown(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)},
                              preferences=Preferences())
        detail = {"last_turn_end_at": 1001, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1002):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])

    def test_stale_retry_and_exited_process_are_ignored(self):
        retry = {"attempt": 1, "error_status": 503,
                 "error": {"message": "busy"}, "ts": 1000}
        mon = SimpleNamespace(hosted_by_sid={"s": make_hosted(retry=retry)},
                              preferences=Preferences())
        detail = {"last_turn_end_at": None, "last_api_error": None}
        with patch.object(util, "now_ts", return_value=1400):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])

        mon.hosted_by_sid = {"s": make_hosted(alive=False, retry=retry)}
        with patch.object(util, "now_ts", return_value=1001):
            http_api.merge_hosted_retry(mon, "s", detail)
        self.assertIsNone(detail["last_api_error"])


if __name__ == "__main__":
    unittest.main()