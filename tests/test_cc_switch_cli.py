import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cc_switch import CCSwitch, SwitchError
from claude_sessions import cc_switch_cli as cli
from claude_sessions import config


SECRET = "sk-cli-secret-token-123456"
BASE_URL = "https://api.cli.test/secret-path?v=1"


def capture_stdout(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn()
    return code, buf.getvalue()


def capture_stderr(fn):
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        code = fn()
    return code, buf.getvalue()


class CCSwitchCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.config_dir = self.home / ".claude"
        self.config_dir.mkdir(parents=True)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.config_dir)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.project = self.root / "project"
        self.project.mkdir()
        self.app = CCSwitch(self.config_dir, home=self.home)
        self.app.init(SECRET, BASE_URL)
        self.write_profile("custom", {
            "model": "sonnet",
            "env": {"ANTHROPIC_MODEL": "preview-model"},
        })

    def write_profile(self, name, data):
        path = self.app.profile_dir / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_cli(self, argv, *, cwd=None, notify_url=None):
        return cli.main(argv, cc=self.app, cwd=str(cwd or self.project),
                        notify_url=notify_url)

    def test_list_and_status_mark_active_and_mask_credentials(self):
        self.app.apply_global("glm", confirm=True)
        code, out = capture_stdout(lambda: self.run_cli(["list"]))
        self.assertEqual(code, 0)
        self.assertIn("* glm (内置)", out)
        self.assertIn("← 当前生效", out)
        self.assertIn("custom (自定义)", out)

        code, out = capture_stdout(lambda: self.run_cli(["status"]))
        self.assertEqual(code, 0)
        self.assertIn("当前 profile   : glm", out)
        self.assertIn("ANTHROPIC_MODEL:", out)
        self.assertIn("已设置", out)
        self.assertIn("https://api.cli.test/…", out)
        for secret in (SECRET, "secret-path", "v=1"):
            self.assertNotIn(secret, out)

        # 未初始化时提示且不崩溃
        fresh_home = self.root / "fresh-home"
        fresh_claude = fresh_home / ".claude"
        fresh_claude.mkdir(parents=True)
        fresh = CCSwitch(fresh_claude, home=fresh_home)
        code, out = capture_stdout(lambda: cli.main(
            ["list"], cc=fresh, cwd=str(self.project), notify_url=""))
        self.assertEqual(code, 0)
        self.assertIn("没有可用的 profile", out)
        code, out = capture_stdout(lambda: cli.main(
            ["status"], cc=fresh, cwd=str(self.project), notify_url=""))
        self.assertEqual(code, 0)
        self.assertIn("尚未初始化", out)

    def test_use_writes_global_settings_and_notifies_server(self):
        calls = []
        with patch.object(cli, "_notify_server",
                          side_effect=lambda url, payload: calls.append((url, payload)) or 2) as notify:
            code, out = capture_stdout(lambda: cli.main(
                ["use", "gpt"], cc=self.app, cwd=str(self.project),
                notify_url="http://127.0.0.1:9999"))
        self.assertEqual(code, 0)
        self.assertIn('已切换 profile "gpt"（全局）', out)
        self.assertIn("2 个存活托管进程", out)
        notify.assert_called_once_with("http://127.0.0.1:9999", {"scope": "global"})
        self.assertEqual(calls, [("http://127.0.0.1:9999", {"scope": "global"})])
        settings = json.loads(self.app.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(settings["_ccSwitchProfile"], "gpt")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], SECRET)

        # 再次切换保留用户字段并备份
        settings["env"]["USER_KEY"] = "keep-me"
        self.app.settings_path.write_text(json.dumps(settings), encoding="utf-8")
        with patch.object(cli, "_notify_server", return_value=None):
            code, out = capture_stdout(lambda: self.run_cli(["use", "glm"]))
        self.assertEqual(code, 0)
        self.assertIn("已备份原文件", out)
        settings = json.loads(self.app.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(settings["_ccSwitchProfile"], "glm")
        self.assertEqual(settings["env"]["USER_KEY"], "keep-me")

    def test_local_and_use_local_write_project_settings_and_notify_scope(self):
        with patch.object(cli, "_notify_server", return_value=1) as notify:
            code, out = capture_stdout(lambda: self.run_cli(
                ["local", "custom"], notify_url="http://127.0.0.1:9999"))
        self.assertEqual(code, 0)
        self.assertIn('已切换 profile "custom"（local）', out)
        self.assertIn("1 个存活托管进程", out)
        target = self.project / ".claude" / "settings.local.json"
        self.assertTrue(target.is_file())
        settings = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(settings["_ccSwitchProfile"], "custom")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "preview-model")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], SECRET)
        notify.assert_called_once_with(
            "http://127.0.0.1:9999",
            {"scope": "local", "cwd": str(self.project.resolve())})

        with patch.object(cli, "_notify_server", return_value=None) as notify:
            code, out = capture_stdout(lambda: self.run_cli(["use", "--local", "glm"]))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["_ccSwitchProfile"], "glm")
        notify.assert_called_once_with(
            cli.DEFAULT_SERVER_URL,
            {"scope": "local", "cwd": str(self.project.resolve())})

    def test_env_print_is_redacted_and_launch_cleans_temp_settings(self):
        code, out = capture_stdout(lambda: self.run_cli(["env", "--print", "custom"]))
        self.assertEqual(code, 0)
        preview = json.loads(out)
        self.assertEqual(preview["env"]["ANTHROPIC_MODEL"], "preview-model")
        self.assertEqual(preview["env"]["ANTHROPIC_AUTH_TOKEN"], "***")
        self.assertEqual(preview["env"]["ANTHROPIC_BASE_URL"], "https://api.cli.test/…")
        for secret in (SECRET, "secret-path", "v=1"):
            self.assertNotIn(secret, out)

        captured = {}

        def fake_run(cmd, env):
            captured["cmd"] = list(cmd)
            captured["env"] = dict(env)
            path = Path(cmd[2])
            captured["path"] = path
            captured["settings"] = json.loads(path.read_text(encoding="utf-8"))
            return 7

        self.app.settings_path.write_text(json.dumps({
            "env": {"ANTHROPIC_SMALL_FAST_MODEL": "inherited-fast"}, "model": "global-model",
        }), encoding="utf-8")

        with patch.object(cli.util, "resolve_claude_bin", return_value="fake-claude"), \
                patch.object(cli, "_run_claude", side_effect=fake_run), \
                patch.dict(os.environ, {"CLAUDECODE": "parent"}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = self.run_cli(["env", "custom", "--resume", "sid-1"])
        self.assertEqual(code, 7)
        self.assertEqual(captured["cmd"][0:2], ["fake-claude", "--settings"])
        self.assertEqual(captured["cmd"][3:], ["--resume", "sid-1"])
        self.assertEqual(captured["cmd"][2], str(captured["path"]))
        self.assertEqual(captured["settings"]["env"]["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertEqual(captured["settings"]["env"]["ANTHROPIC_MODEL"], "preview-model")
        self.assertNotIn("CLAUDECODE", captured["env"])
        self.assertFalse(captured["path"].exists(), "退出后应清理临时 settings")
        self.assertIn('会话配置 "custom"', err.getvalue())
        self.assertIn("可能从下层 settings 继承", err.getvalue())
        self.assertIn("ANTHROPIC_SMALL_FAST_MODEL", err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

        # `--` 分隔符不传给 claude
        with patch.object(cli.util, "resolve_claude_bin", return_value="fake-claude"), \
                patch.object(cli, "_run_claude", return_value=0) as run, \
                contextlib.redirect_stderr(io.StringIO()):
            self.run_cli(["env", "custom", "--", "--version"])
        self.assertEqual(run.call_args.args[0][3:], ["--version"])

    def test_init_sync_and_remove_reuse_backend_and_notify(self):
        fresh_home = self.root / "init-home"
        fresh_claude = fresh_home / ".claude"
        fresh_claude.mkdir(parents=True)
        fresh = CCSwitch(fresh_claude, home=fresh_home)
        with patch.object(cli, "_read_secret", return_value="sk-init-secret-999") as secret, \
                patch.object(cli, "_read_input", return_value="https://api.init.test") as ask, \
                patch.object(cli, "_notify_server", return_value=1) as notify:
            code, out = capture_stdout(lambda: cli.main(
                ["init"], cc=fresh, cwd=str(self.project), notify_url="http://srv"))
        self.assertEqual(code, 0)
        self.assertIn("cc-switch 已初始化", out)
        self.assertNotIn("sk-init-secret-999", out)
        self.assertEqual(secret.call_count, 1)
        self.assertEqual(ask.call_count, 1)
        private = json.loads((fresh_home / ".cc-switch" / "private.json").read_text("utf-8"))
        self.assertEqual(private["ANTHROPIC_AUTH_TOKEN"], "sk-init-secret-999")
        notify.assert_called_once_with("http://srv", {"scope": "profiles"})

        # 已有凭据时先确认；拒绝则不改动
        with patch.object(cli, "_read_input", return_value="n") as ask, \
                patch.object(cli, "_read_secret") as secret, \
                patch.object(cli, "_notify_server") as notify:
            code, out = capture_stdout(lambda: cli.main(
                ["init"], cc=fresh, cwd=str(self.project), notify_url="http://srv"))
        self.assertEqual(code, 2)
        self.assertIn("保留现有配置", out)
        secret.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(json.loads((fresh_home / ".cc-switch" / "private.json").read_text("utf-8"))
                         ["ANTHROPIC_AUTH_TOKEN"], "sk-init-secret-999")

        # sync 保留用户改过的内置 profile，并通知变化集合
        self.app.profile_dir.joinpath("glm.json").write_text('{"model":"user-edit"}', encoding="utf-8")
        self.app.profile_dir.joinpath("kimi.json").unlink()
        with patch.object(cli, "_notify_server", return_value=0) as notify:
            code, out = capture_stdout(lambda: cli.main(
                ["sync"], cc=self.app, cwd=str(self.project), notify_url="http://srv"))
        self.assertEqual(code, 0)
        self.assertIn("保留本地修改或冲突：glm", out)
        self.assertIn("已同步内置 profile：gpt、kimi", out)
        self.assertTrue((self.app.profile_dir / "kimi.json").is_file())
        notify.assert_called_once_with("http://srv", {"scope": "profiles", "profiles": ["kimi"]})

        # remove 删除自定义 profile 并通知；内置不能删除
        with patch.object(cli, "_notify_server", return_value=1) as notify:
            code, out = capture_stdout(lambda: cli.main(
                ["remove", "custom"], cc=self.app, cwd=str(self.project), notify_url="http://srv"))
        self.assertEqual(code, 0)
        self.assertIn('已删除 profile "custom"', out)
        self.assertFalse((self.app.profile_dir / "custom.json").exists())
        notify.assert_called_once_with(
            "http://srv", {"scope": "profiles", "profiles": ["custom"]})
        code, err = capture_stderr(lambda: self.run_cli(["remove", "gpt"]))
        self.assertEqual(code, 1)
        self.assertIn("内置 profile 不能删除", err)

    def test_add_and_edit_open_target_paths(self):
        opened = []
        with patch.object(cli, "_open_editor", side_effect=lambda path: opened.append(Path(path))):
            code, out = capture_stdout(lambda: self.run_cli(["add", "newone"]))
        self.assertEqual(code, 0)
        self.assertIn("已创建 profile", out)
        target = self.app.profile_dir / "newone.json"
        self.assertEqual(opened, [target])
        self.assertEqual(json.loads(target.read_text("utf-8")), {"model": "sonnet"})

        opened.clear()
        with patch.object(cli, "_open_editor", side_effect=lambda path: opened.append(Path(path))):
            code, out = capture_stdout(lambda: self.run_cli(["edit", "newone"]))
            self.assertEqual(code, 0)
            code, out = capture_stdout(lambda: self.run_cli(["edit", "--base"]))
            self.assertEqual(code, 0)
            code, out = capture_stdout(lambda: self.run_cli(["edit", "--private"]))
            self.assertEqual(code, 0)
        self.assertEqual(opened, [
            target, self.app.config_dir / "base.json",
            self.app.config_dir / "private.json"])

        # 编辑内置 profile 给出保留提示
        opened.clear()
        with patch.object(cli, "_open_editor", side_effect=lambda path: opened.append(Path(path))):
            code, out = capture_stdout(lambda: self.run_cli(["edit", "glm"]))
        self.assertEqual(code, 0)
        self.assertIn("内置 profile", out)
        self.assertEqual(opened, [self.app.profile_dir / "glm.json"])

        # 参数缺失/冲突/不存在
        code, err = capture_stderr(lambda: self.run_cli(["edit"]))
        self.assertEqual(code, 1)
        self.assertIn("请指定一个 profile", err)
        code, err = capture_stderr(lambda: self.run_cli(["edit", "--base", "--private"]))
        self.assertEqual(code, 1)
        self.assertIn("请指定一个 profile", err)
        code, err = capture_stderr(lambda: self.run_cli(["edit", "missing"]))
        self.assertEqual(code, 1)
        self.assertIn("不存在", err)
        code, err = capture_stderr(lambda: self.run_cli(["add", "glm"]))
        self.assertEqual(code, 1)

        # 编辑器启动失败给出固定错误，不泄露配置
        with patch.object(cli, "_open_editor", side_effect=SwitchError(500, "编辑器启动失败")):
            code, err = capture_stderr(lambda: self.run_cli(["edit", "newone"]))
        self.assertEqual(code, 1)
        self.assertIn("编辑器启动失败", err)

    def test_apply_template_merges_base_settings_for_use_and_local(self):
        rev = self.app.base_get()["revision"]
        self.app.base_save(json.dumps({
            "env": {},
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {"PreToolUse": []},
        }), rev)
        with patch.object(cli, "_notify_server", return_value=None):
            code, out = capture_stdout(lambda: self.run_cli(
                ["use", "custom", "--apply-template"]))
        self.assertEqual(code, 0)
        settings = json.loads(self.app.settings_path.read_text("utf-8"))
        self.assertEqual(settings["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(settings["hooks"], {"PreToolUse": []})
        self.assertEqual(settings["_ccSwitchProfile"], "custom")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "preview-model")

        target = self.project / ".claude" / "settings.local.json"
        with patch.object(cli, "_notify_server", return_value=None):
            code, out = capture_stdout(lambda: self.run_cli(
                ["local", "custom", "--apply-template"]))
        self.assertEqual(code, 0)
        local = json.loads(target.read_text("utf-8"))
        self.assertEqual(local["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(local["_ccSwitchProfile"], "custom")

        # 不带 --apply-template 时不合并 base 的 permissions/hooks
        target.unlink()
        with patch.object(cli, "_notify_server", return_value=None):
            code, out = capture_stdout(lambda: self.run_cli(["local", "custom"]))
        self.assertEqual(code, 0)
        plain = json.loads(target.read_text("utf-8"))
        self.assertNotIn("permissions", plain)
        self.assertNotIn("hooks", plain)

    def test_edit_rejects_symlinked_config_dir_for_base_and_private(self):
        outside = self.root / "outside-cc"
        outside.mkdir()
        (outside / "base.json").write_text('{"env": {}}', encoding="utf-8")
        (outside / "private.json").write_text(json.dumps({
            "ANTHROPIC_AUTH_TOKEN": SECRET, "ANTHROPIC_BASE_URL": BASE_URL,
        }), encoding="utf-8")
        home = self.root / "sym-home"
        home.mkdir()
        try:
            os.symlink(outside, home / ".cc-switch", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("平台不允许创建目录符号链接")
        claude = home / ".claude"
        claude.mkdir(parents=True)
        sym = CCSwitch(claude, home=home)
        for option in ("--base", "--private"):
            with patch.object(cli, "_open_editor") as editor:
                code, err = capture_stderr(lambda opt=option: cli.main(
                    ["edit", opt], cc=sym, cwd=str(self.project), notify_url=""))
            self.assertEqual(code, 1)
            self.assertIn("符号链接", err)
            editor.assert_not_called()
            self.assertNotIn(SECRET, err)

    def test_switch_errors_are_reported_without_secrets(self):
        code, err = capture_stderr(lambda: self.run_cli(["local", "missing"]))
        self.assertEqual(code, 1)
        self.assertIn("不存在或不可用：missing", err)
        self.assertNotIn(SECRET, err)
        self.assertFalse((self.project / ".claude" / "settings.local.json").exists())

        code, err = capture_stderr(lambda: self.run_cli(["env", "missing"]))
        self.assertEqual(code, 1)
        self.assertIn("不存在或不可用：missing", err)

        # 写入被锁时给固定错误，不泄露凭据
        lock = self.app.config_dir / ".write-lock"
        lock.mkdir()
        try:
            with patch.object(cli, "_notify_server") as notify:
                code, err = capture_stderr(lambda: self.run_cli(["use", "glm"]))
            self.assertEqual(code, 1)
            self.assertIn("配置繁忙", err)
            notify.assert_not_called()
        finally:
            lock.rmdir()


if __name__ == "__main__":
    unittest.main()
