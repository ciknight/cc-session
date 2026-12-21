import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cc_switch import SwitchError
from claude_sessions import cc_launch, config, util


def _norm(path):
    return os.path.normcase(os.path.normpath(str(path)))


class MapStore:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key):
        return self.values.get(key)


class ProjectStore:
    def __init__(self, data=None):
        self.data = {_norm(k): dict(v) for k, v in (data or {}).items()}

    def get(self, cwd):
        return self.data.get(_norm(cwd))


class FakeSwitch:
    def __init__(self, patches=None, error=None):
        self.patches = dict(patches or {})
        self.error = error

    def load_env_settings(self, profile):
        if self.error is not None:
            raise self.error
        return self.patches.get(profile, {})


class CcLaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / "claude")
        self.config_patch.start()

    def tearDown(self):
        self.config_patch.stop()
        self.tmp.cleanup()

    def test_strip_settings_args_removes_both_forms(self):
        args = ["-p", "--settings", "a.json", '--settings={"x":1}', "--model", "m"]
        cleaned, values = cc_launch.strip_settings_args(args)
        self.assertEqual(cleaned, ["-p", "--model", "m"])
        self.assertEqual(values, ["a.json", '{"x":1}'])
        # 原列表不被修改
        self.assertEqual(args[1], "--settings")

    def test_load_user_settings_file_and_inline_merge_later_wins(self):
        path = self.root / "user-settings.json"
        path.write_text(json.dumps({
            "env": {"A": "file", "B": "file"}, "hooks": {"PreToolUse": []},
            "items": [1, 2]}), encoding="utf-8")
        merged = cc_launch.load_user_settings([
            str(path), '{"env": {"B": "inline", "C": "new"}, "items": [3]}'])
        self.assertEqual(merged["env"], {"A": "file", "B": "inline", "C": "new"})
        self.assertEqual(merged["items"], [3])

        secret = "SECRET-TOKEN-VALUE"
        bad_cases = [
            [str(self.root / "missing.json")],
            ['{"env": {"ANTHROPIC_AUTH_TOKEN": "' + secret + '",'],
            [str(self._write_json("not-object.json", ["x"]))],
            [str(self._write_json("bad-text.json", secret))],
        ]
        for values in bad_cases:
            with self.subTest(values=values):
                with self.assertRaises(SwitchError) as ctx:
                    cc_launch.load_user_settings(values)
                self.assertEqual(ctx.exception.code, 400)
                self.assertEqual(ctx.exception.message,
                                 "无法读取 --claude-args 的 --settings 配置")
                self.assertNotIn(secret, str(ctx.exception))

    def _write_json(self, name, payload):
        path = self.root / name
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_build_profile_settings_user_overrides_profile_and_hook_preserved(self):
        patch_data = {
            "env": {"ANTHROPIC_MODEL": "m-glm", "ANTHROPIC_AUTH_TOKEN": "token",
                    "EXTRA": "profile"},
            "effortLevel": "high"}
        user = {"env": {"ANTHROPIC_MODEL": "user-model", "X": "1"},
                "model": "sonnet",
                "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": "echo user"}]}]}}
        hook = {"hooks": {"PreToolUse": [{
            "matcher": "AskUserQuestion",
            "hooks": [{"type": "command", "command": "python monitor.py hook"}]}]}}
        result = cc_launch.build_profile_settings(patch_data, user, hook)
        self.assertEqual(result["env"]["ANTHROPIC_MODEL"], "user-model")
        self.assertEqual(result["env"]["ANTHROPIC_AUTH_TOKEN"], "token")
        self.assertEqual(result["env"]["EXTRA"], "profile")
        self.assertEqual(result["env"]["X"], "1")
        self.assertEqual(result["effortLevel"], "high")
        self.assertEqual(result["model"], "sonnet")
        rules = result["hooks"]["PreToolUse"]
        self.assertTrue(any(rule.get("matcher") == "Bash" for rule in rules))
        monitor_rules = [rule for rule in rules if rule.get("matcher") == "AskUserQuestion"]
        self.assertEqual(len(monitor_rules), 1)
        # 幂等：再次合并不会重复注册 monitor hook
        again = cc_launch.build_profile_settings(patch_data, result, hook)
        monitor_rules = [rule for rule in again["hooks"]["PreToolUse"]
                         if rule.get("matcher") == "AskUserQuestion"]
        self.assertEqual(len(monitor_rules), 1)
        # 无法合并 hook 时保留未加 hook 的合并结果并记日志
        with patch.object(util, "safe_log") as log:
            broken = cc_launch.build_profile_settings(
                patch_data, {"hooks": "not-an-object"}, hook)
        self.assertNotIn("monitor.py", json.dumps(broken, ensure_ascii=False))
        self.assertTrue(log.called)
        self.assertEqual(broken["env"]["ANTHROPIC_MODEL"], "m-glm")
        # patch 输入不被就地修改
        self.assertEqual(patch_data["env"], {"ANTHROPIC_MODEL": "m-glm",
                                             "ANTHROPIC_AUTH_TOKEN": "token",
                                             "EXTRA": "profile"})

    def test_prepare_profile_launch_writes_0600_temp_and_cleanup_and_sweep(self):
        old_settings = self.root / "old.json"
        old_settings.write_text(json.dumps({"env": {"OLD": "1"}}), encoding="utf-8")
        patch_data = {"env": {"NEW": "2"}, "effortLevel": "high"}
        args, path = cc_launch.prepare_profile_launch(
            ["-p", "--settings", str(old_settings), "--settings={\"model\":\"haiku\"}",
             "--model", "arg", "--verbose"],
            patch_data, {"hooks": {"PreToolUse": []}})
        self.assertEqual(args, ["-p", "--model", "arg", "--verbose"])
        self.assertTrue(path.exists())
        self.assertIn(str(path.parent), [str(p) for p in [config.CLAUDE_DIR / "claude-sessions"
                                                          / "cc-switch-env"]])
        self.assertEqual(path.parent.parent.name, "claude-sessions")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["env"], {"OLD": "1", "NEW": "2"})
        self.assertEqual(data["effortLevel"], "high")
        self.assertEqual(data["model"], "haiku")
        self.assertIn("PreToolUse", data["hooks"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode) & 0o777, 0o700)

        cc_launch.remove_temp_settings(path)
        self.assertFalse(path.exists())
        cc_launch.remove_temp_settings(path)   # 重复删除安全

        folder = config.CLAUDE_DIR / "claude-sessions" / "cc-switch-env"
        old = folder / "old-env.json"
        fresh = folder / "fresh-env.json"
        old.write_text("{}", encoding="utf-8")
        fresh.write_text("{}", encoding="utf-8")
        os.utime(old, (0, 0))
        future = time.time() + 120
        os.utime(fresh, (future, future))
        removed = cc_launch.sweep_stale_settings(0)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(cc_launch.sweep_stale_settings(), 0)

    def test_prepare_profile_launch_maps_merge_validation_errors(self):
        with self.assertRaises(SwitchError) as ctx:
            cc_launch.prepare_profile_launch(
                [], {"__proto__": {"polluted": True}})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(ctx.exception.message, "无法合并 --claude-args 的 --settings 配置")

    def test_resolution_helpers_precedence(self):
        cwd = str(self.root)
        project_root = str(self.root / "project")
        child = str(self.root / "project" / "web" / "sub")
        project_default = ProjectStore({
            project_root: {"profile": "proj-prof", "model": "proj-model"}})
        mon = SimpleNamespace(
            profiles=MapStore({"sid": "sess-prof"}),
            project_cc=project_default,
            preferences=MapStore({"sid": "sess-model"}),
            cc_switch=FakeSwitch({"proj-prof": {
                "model": "profile-model", "effortLevel": "high",
                "env": {"ANTHROPIC_MODEL": "env-model"}}}),
            project_map=lambda: {str(self.root / "project"): project_root},
        )
        self.assertEqual(cc_launch.effective_profile(mon, "sid", cwd), "sess-prof")
        self.assertEqual(cc_launch.effective_profile(mon, "sid", child), "sess-prof")
        self.assertEqual(cc_launch.effective_profile(mon, "sid", cwd, override="ovr"), "ovr")
        self.assertIsNone(cc_launch.effective_profile(mon, "sid", cwd, override=None))
        self.assertEqual(cc_launch.effective_profile(mon, None, child), "proj-prof")
        mon.profiles.values.clear()
        self.assertEqual(cc_launch.effective_profile(mon, "sid", child), "proj-prof")
        project_default.data.clear()
        self.assertIsNone(cc_launch.effective_profile(mon, "sid", cwd))
        self.assertEqual(cc_launch.project_root_cwd(mon, ""), "")
        self.assertEqual(cc_launch.project_root_cwd(
            SimpleNamespace(project_map=lambda: {}),
            str(self.root / "a" / ".claude" / "worktrees" / "w")),
            str(self.root / "a"))
        roots = cc_launch.normalized_project_map({
            str(self.root / "project"): str(self.root / "project"),
            str(self.root / "project" / "web"): str(self.root / "project"),
        })
        # 传入预计算 roots 时不再调用 project_map，并用父目录最长前缀匹配
        no_map = SimpleNamespace(project_map=lambda: (_ for _ in ()).throw(
            AssertionError("不应重新计算 project_map")))
        self.assertEqual(cc_launch.project_root_cwd(
            no_map, str(self.root / "project" / "web" / "sub"), roots=roots),
            str(self.root / "project"))
        self.assertEqual(cc_launch.project_root_from_roots(roots, ""), "")

        self.assertEqual(cc_launch.effective_model(mon, "sid", cwd), "sess-model")
        mon.preferences.values.clear()
        project_default.data[_norm(project_root)] = {
            "profile": "proj-prof", "model": "proj-model"}
        self.assertEqual(cc_launch.effective_model(mon, "sid", child), "proj-model")
        project_default.data.clear()
        self.assertIsNone(cc_launch.effective_model(mon, "sid", cwd))

        patch_data = {"model": "profile-model", "effortLevel": "high",
                      "env": {"ANTHROPIC_MODEL": "env-model"}}
        self.assertEqual(cc_launch.patch_default_model(patch_data), "profile-model")
        self.assertEqual(cc_launch.patch_default_model(
            {"env": {"ANTHROPIC_MODEL": "env-model"}}), "env-model")
        self.assertIsNone(cc_launch.patch_default_model({"model": "--bad"}))
        self.assertIsNone(cc_launch.patch_default_model(None))
        self.assertEqual(cc_launch.patch_effort(patch_data), "high")
        self.assertIsNone(cc_launch.patch_effort({"effortLevel": "ultra"}))
        self.assertIsNone(cc_launch.patch_effort(None))

        self.assertEqual(cc_launch.launch_model("resolved", patch_data,
                                                ["--model", "arg"]), "resolved")
        self.assertEqual(cc_launch.launch_model(None, patch_data,
                                                ["--model", "arg"]), "profile-model")
        self.assertIsNone(cc_launch.launch_model(None, None,
                                                 ["--model", "arg"]))
        self.assertIsNone(cc_launch.launch_model(None, None, []))
        self.assertEqual(cc_launch.launch_effort("low", patch_data,
                                                 ["--effort", "max"]), "low")
        self.assertEqual(cc_launch.launch_effort(None, patch_data,
                                                 ["--effort", "max"]), "high")
        self.assertEqual(cc_launch.launch_effort(None, None,
                                                 ["--effort", "max"]), "max")
        self.assertIsNone(cc_launch.launch_effort(None, None, []))

        self.assertIsNone(cc_launch.profile_patch(mon, None))
        self.assertEqual(cc_launch.profile_patch(mon, "proj-prof")["model"],
                         "profile-model")
        failing = SimpleNamespace(cc_switch=FakeSwitch(
            error=SwitchError(400, "cc-switch profile 不存在或不可用：gone")))
        with self.assertRaises(SwitchError) as ctx:
            cc_launch.profile_patch(failing, "gone")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("不存在或不可用", ctx.exception.message)


if __name__ == "__main__":
    unittest.main()