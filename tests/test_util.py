import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import util


class ResolveClaudeBinTests(unittest.TestCase):
    def test_path_is_within_normalizes_dotdot(self):
        base = str(Path(tempfile.gettempdir()) / "proj")
        self.assertTrue(util.path_is_within(
            str(Path(base) / "videos" / ".cache"), base))
        self.assertFalse(util.path_is_within(
            str(Path(base) / ".." / "other"), base))

    def test_is_windows_batch_path(self):
        self.assertTrue(util.is_windows_batch_path(r"C:\npm\claude.cmd"))
        self.assertTrue(util.is_windows_batch_path("claude.CMD"))
        self.assertTrue(util.is_windows_batch_path(r"C:\a.bat\claude.exe"))
        self.assertFalse(util.is_windows_batch_path(r"C:\bin\claude.exe"))
        self.assertFalse(util.is_windows_batch_path(
            "node_modules/@anthropic-ai/claude-code/bin/claude.exe"))
        self.assertFalse(util.is_windows_batch_path(""))

    def test_non_windows_keeps_shim(self):
        resolved = util.resolve_claude_bin(
            "claude", which=lambda name: "/usr/local/bin/claude",
            platform_name="Linux")
        self.assertEqual(resolved, "/usr/local/bin/claude")

    def test_windows_native_exe_detection(self):
        self.assertTrue(util.is_windows_native_exe(r"C:\bin\claude.EXE"))
        self.assertTrue(util.is_windows_native_exe("claude.com"))
        self.assertFalse(util.is_windows_native_exe("/f/nodejs/claude"))
        self.assertFalse(util.is_windows_native_exe("claude.cmd"))

    def test_windows_prefers_native_for_extensionless_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shim = Path(tmp) / "claude"
            shim.write_text("#!/bin/sh\n")
            exe = (Path(tmp) / "node_modules" / "@anthropic-ai" / "claude-code"
                   / "bin" / "claude.exe")
            exe.parent.mkdir(parents=True)
            exe.write_text("")

            def which(name):
                return str(shim) if name == "claude" else None

            resolved = util.resolve_claude_bin("claude", which=which,
                                               platform_name="Windows", home=home)
        self.assertEqual(resolved, str(exe))

    def test_explicit_batch_path_is_respected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            wrapper = Path(tmp) / "tools" / "custom-wrapper.cmd"
            wrapper.parent.mkdir(parents=True)
            wrapper.write_text("")
            other_exe = Path(tmp) / "other" / "claude.exe"
            other_exe.parent.mkdir()
            other_exe.write_text("")

            def which(name):
                if name == "claude.exe":
                    return str(other_exe)
                return str(wrapper) if str(name) == str(wrapper) else None

            resolved = util.resolve_claude_bin(str(wrapper), which=which,
                                               platform_name="Windows", home=home)
        self.assertEqual(resolved, str(wrapper))

    def test_custom_command_name_is_respected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shim = Path(tmp) / "my-claude.cmd"
            shim.write_text("")
            other_exe = Path(tmp) / "other" / "claude.exe"
            other_exe.parent.mkdir()
            other_exe.write_text("")

            def which(name):
                if name == "claude.exe":
                    return str(other_exe)
                return str(shim) if name == "my-claude" else None

            resolved = util.resolve_claude_bin("my-claude", which=which,
                                               platform_name="Windows", home=home)
        self.assertEqual(resolved, str(shim))

    def test_windows_prefers_sibling_native_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "claude.cmd"
            shim.write_text("")
            exe = (Path(tmp) / "node_modules" / "@anthropic-ai" / "claude-code"
                   / "bin" / "claude.exe")
            exe.parent.mkdir(parents=True)
            exe.write_text("")

            def which(name):
                return str(shim) if name == "claude" else None

            resolved = util.resolve_claude_bin("claude", which=which,
                                               platform_name="Windows",
                                               home=Path(tmp) / "home")
        self.assertEqual(resolved, str(exe))

    def test_windows_prefers_path_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "claude.cmd"
            shim.write_text("")
            exe = Path(tmp) / "native" / "claude.exe"
            exe.parent.mkdir()
            exe.write_text("")

            def which(name):
                return {"claude": str(shim), "claude.exe": str(exe)}.get(name)

            resolved = util.resolve_claude_bin("claude", which=which,
                                               platform_name="Windows",
                                               home=Path(tmp) / "home")
        self.assertEqual(resolved, str(exe))

    def test_windows_keeps_batch_when_no_native_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shim = Path(tmp) / "claude.cmd"
            shim.write_text("")

            def which(name):
                return str(shim) if name == "claude" else None

            resolved = util.resolve_claude_bin("claude", which=which,
                                               platform_name="Windows", home=home)
        self.assertEqual(resolved, str(shim))


class ChildEnvTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def _git(self, name, folders):
        root = Path(self.temp.name) / name
        for folder in folders:
            (root / folder).mkdir(parents=True)
        return root

    def test_git_bash_is_derived_when_git_is_not_in_the_default_location(self):
        root = self._git("Git", ["cmd", "bin", "mingw64/bin"])
        (root / "cmd" / "git.exe").touch()
        (root / "mingw64" / "bin" / "git.exe").touch()
        (root / "bin" / "bash.exe").touch()
        # Git Bash 窗口里 mingw64/bin 排在 cmd 前面：命令行自己找不到 Git Bash
        path = os.pathsep.join([str(root / "mingw64" / "bin"), str(root / "cmd"), r"C:\WINDOWS\system32"])
        with patch.object(util.os, "name", "nt"):
            env = util.child_env(cwd=None, base={"PATH": path})
        self.assertEqual(Path(env["CLAUDE_CODE_GIT_BASH_PATH"]), (root / "bin" / "bash.exe").resolve())
        self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH", {"PATH": path})

    def test_git_bash_searches_every_git_on_path_and_skips_git_without_bash(self):
        naked = self._git("MinGit", ["cmd"])
        (naked / "cmd" / "git.exe").touch()
        good = self._git("Git", ["cmd", "usr/bin", "bin"])
        for folder in ("cmd", "usr/bin"):
            (good / folder / "git.exe").touch()
        (good / "bin" / "bash.exe").touch()
        path = os.pathsep.join([str(naked / "cmd"), str(good / "usr" / "bin")])
        self.assertEqual(Path(util.git_bash_from_path({"PATH": path})),
                         (good / "bin" / "bash.exe").resolve())

    def test_explicit_git_bash_and_other_platforms_are_left_alone(self):
        root = self._git("Git", ["cmd", "bin"])
        (root / "cmd" / "git.exe").touch()
        (root / "bin" / "bash.exe").touch()
        path = str(root / "cmd")
        base = {"PATH": path, "CLAUDE_CODE_GIT_BASH_PATH": r"D:\Tools\bash.exe"}
        with patch.object(util.os, "name", "nt"):
            self.assertEqual(util.child_env(cwd=None, base=base)["CLAUDE_CODE_GIT_BASH_PATH"],
                             r"D:\Tools\bash.exe")
        with patch.object(util.os, "name", "posix"):
            self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH", util.child_env(cwd=None, base={"PATH": path}))
        self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH",
                         util.child_env(cwd=None, base={"PATH": str(self.temp.name)}))

    def test_drops_parent_session_vars_keeps_user_config(self):
        base = {
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "parent",
            "CLAUDE_CODE_CHILD_SESSION": "1",
            "CLAUDE_CODE_MESSAGING_SOCKET": "pipe",
            "ANTHROPIC_API_KEY": "key",
            "HTTP_PROXY": "http://proxy",
            "PATH": "/bin",
        }
        env = util.child_env(cwd=r"F:\code\project", base=base)
        for key in util.CHILD_ENV_DROP:
            self.assertNotIn(key, env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "key")
        self.assertEqual(env["HTTP_PROXY"], "http://proxy")
        self.assertEqual(env["PWD"], r"F:\code\project")
        # 不修改传入的 base
        self.assertIn("CLAUDECODE", base)


class ResultErrorTextTests(unittest.TestCase):
    def test_combines_structured_fields(self):
        data = {
            "result": "API Error: 529 overloaded",
            "errors": ["overloaded", "overloaded"],
            "api_error_status": 529,
            "terminal_reason": "api_error",
            "subtype": "error_during_execution",
        }
        self.assertEqual(
            util.result_error_text(data),
            "API Error: 529 overloaded | overloaded | HTTP 529 | api_error")

    def test_falls_back_to_subtype_then_text(self):
        self.assertEqual(util.result_error_text({"subtype": "error_max_turns"}),
                         "error_max_turns")
        self.assertEqual(util.result_error_text({}, "stderr detail"),
                         "stderr detail")
        self.assertEqual(util.result_error_text(None, "stderr detail"),
                         "stderr detail")

    def test_accepts_string_errors(self):
        self.assertEqual(util.result_error_text({"errors": "boom"}),
                         "boom")

    def test_success_subtype_is_not_an_error_reason(self):
        self.assertEqual(util.result_error_text({"subtype": "success"}), "error")
        self.assertEqual(util.result_error_text({}, ""), "error")


class ErrorTextTransformTests(unittest.TestCase):
    """浏览器展示的文本变换必须在首次裁剪之前拿到完整原文。

    错误文本里可能夹着密钥，若先 clip 再打码，跨过裁剪边界的候选只剩半截，
    规则无法识别整段。分类仍按原文做，展示文本才走变换。
    """

    def test_result_error_text_transforms_before_clipping(self):
        seen = []

        def transform(text):
            seen.append(text)
            return "masked:" + text

        out = util.result_error_text({"result": "x" * 400},
                                     text_transform=transform)
        self.assertEqual(seen, ["x" * 400])
        self.assertEqual(out, "masked:" + "x" * 400)

    def test_result_error_text_clips_after_transforming(self):
        out = util.result_error_text({"result": "boom"}, text_transform=lambda t: "m" * 600)
        self.assertEqual(out, "m" * 500 + "…")

    def test_api_error_fields_transforms_before_clipping_and_classifies_raw(self):
        seen = []

        def transform(text):
            seen.append(text)
            return "<hidden>"

        raw = "z" * 310 + " rate limit"
        fields = util.api_error_fields({"error": {"message": raw}},
                                       text_transform=transform)
        self.assertEqual(seen, [raw])
        self.assertEqual(fields["text"], "<hidden>")
        # 分类看原文：限流标记在裁剪边界之外也要认出
        self.assertEqual(fields["kind"], "rate_limit")

    def test_api_error_fields_default_text_is_transformed(self):
        out = util.api_error_fields({}, text_transform=lambda t: "T:" + t)
        self.assertEqual(out["text"], "T:模型服务暂时不可用")


class ActiveRateLimitTests(unittest.TestCase):
    def test_expired_record_is_hidden(self):
        self.assertIsNone(util.active_rate_limit(
            {"status": "rejected", "resets_at": 100}, now=101))
        self.assertEqual(
            util.active_rate_limit({"status": "allowed", "resets_at": 200},
                                   now=100)["status"],
            "allowed")

    def test_record_without_reset_or_invalid(self):
        self.assertEqual(util.active_rate_limit({"status": "rejected"}, now=100),
                         {"status": "rejected"})
        self.assertIsNone(util.active_rate_limit(None, now=100))
        self.assertIsNone(util.active_rate_limit("bad", now=100))


if __name__ == "__main__":
    unittest.main()