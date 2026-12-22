import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cc_switch
from cc_switch import (
    KEEP_SECRET, MANAGED_KEYS, SwitchError, UNSAFE_KEYS, CCSwitch,
    build_settings, deep_merge, endpoint, list_profiles, load_profile_bundle,
    managed_key, model_options_from_env, model_settings, normalize_settings_env,
    profile_summary, redact_settings_content, restore_secret_placeholders,
    safe_url, validate_private, validate_settings,
)


def write_json(path, data, bom=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False)
    if bom:
        path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    else:
        path.write_text(text, encoding="utf-8")
    return path


class PureLogicTests(unittest.TestCase):
    def test_validate_settings_and_private_rules(self):
        secret = "secret-sentinel-value"
        self.assertEqual(validate_settings({"env": {"A": secret}}), {"env": {"A": secret}})
        self.assertEqual(validate_settings({"model": "opus", "env": {}}),
                         {"model": "opus", "env": {}})
        for bad in (None, [], "x", 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_settings(bad)
        for bad in ({"model": ""}, {"model": "   "}, {"model": 1}, {"model": None},
                    {"env": []}, {"env": None}, {"env": {"": secret}},
                    {"env": {"A=B": secret}}, {"env": {"A\x00B": secret}},
                    {"env": {"A": 1}}, {"env": {"A": True}}, {"env": {"A": None}},
                    {"env": {"A": [secret]}}, {"env": {"A": "x\x00" + secret}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                validate_settings(bad, "source-secret-name")
            self.assertNotIn(secret, str(caught.exception))
            self.assertNotIn("source-secret-name", str(caught.exception))

        priv = {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://api.test"}
        self.assertIs(validate_private(priv), priv)
        self.assertEqual(validate_private(
            {**priv, "ANTHROPIC_BASE_URL": "http://ai.test/"})["ANTHROPIC_BASE_URL"],
            "http://ai.test/")
        for bad in (None, [], {"ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "  ", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\nb", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\rb", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\x00b", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": 7, "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "ftp://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://u:p@a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://u@a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/#x"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/ x"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/\x00"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "not a url"},
                    {"ANTHROPIC_AUTH_TOKEN": secret}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                validate_private(bad)
            self.assertNotIn(secret, str(caught.exception))

        self.assertEqual(endpoint("https://api.test/"), "https://api.test")
        self.assertEqual(endpoint("https://api.test/v1/"), "https://api.test/v1")
        self.assertEqual(endpoint("https://api.test/v1"), "https://api.test/v1")
        self.assertEqual(endpoint("HTTP://API.TEST:8080/x"), "HTTP://API.TEST:8080/x")
        for bad in ("", " ", "https://", "https://user@host", "https://host/#f",
                    "javascript:alert(1)", "https://host/\n", None, 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                endpoint(bad)
            self.assertNotIn("user@host", str(caught.exception))

        original = {"env": {"FLAG": True, "OFF": False, "NUM": 12, "RATIO": 1.5,
                            "ANTHROPIC_AUTH_TOKEN": True, "ANTHROPIC_BASE_URL": 3,
                            "__proto__": True, "KEEP": "x", "BAD": float("nan")}}
        normalized = normalize_settings_env(original)
        self.assertEqual({k: v for k, v in normalized["env"].items() if k != "BAD"}, {
            "FLAG": "true", "OFF": "false", "NUM": "12", "RATIO": "1.5",
            "ANTHROPIC_AUTH_TOKEN": True, "ANTHROPIC_BASE_URL": 3,
            "__proto__": True, "KEEP": "x"})
        self.assertNotEqual(normalized["env"]["BAD"], normalized["env"]["BAD"])
        self.assertIs(original["env"]["FLAG"], True)
        with self.assertRaises(ValueError):
            validate_settings(normalized)

        self.assertEqual(MANAGED_KEYS, frozenset({
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
            "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "API_TIMEOUT_MS",
            "CLAUDE_CODE_EFFORT_LEVEL"}))
        self.assertEqual(UNSAFE_KEYS, frozenset({"__proto__", "prototype", "constructor"}))
        for key in MANAGED_KEYS:
            self.assertTrue(managed_key(key), key)
        for key in ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL_DESCRIPTION",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL_SUPPORTED_CAPABILITIES",
                    "ANTHROPIC_DEFAULT_42_MODEL"):
            self.assertTrue(managed_key(key), key)
        for key in ("ENABLE_TOOL_SEARCH", "ANTHROPIC_DEFAULT_OPUS_MODEL_X",
                    "anthropic_default_opus_model", "CLAUDE_CODE_MODEL_CAPABILITIES",
                    "", None, 1):
            self.assertFalse(managed_key(key), key)

    def test_build_settings_merges_base_profile_private_and_rejects_cross_endpoint(self):
        priv = {"ANTHROPIC_AUTH_TOKEN": "priv-token",
                "ANTHROPIC_BASE_URL": "https://private.test/"}
        base = {"env": {"ATTR": "0"}, "permissions": {"allow": []}}
        profile = {"model": "opus", "env": {"ANTHROPIC_MODEL": "opus-x"}}
        result = build_settings(base, profile, priv)
        self.assertEqual(result, {
            "env": {"ATTR": "0", "ANTHROPIC_MODEL": "opus-x",
                    "ANTHROPIC_AUTH_TOKEN": "priv-token",
                    "ANTHROPIC_BASE_URL": "https://private.test/"},
            "permissions": {"allow": []}, "model": "opus"})
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", base["env"])

        override = {"model": "custom", "env": {
            "ANTHROPIC_AUTH_TOKEN": "profile-token",
            "ANTHROPIC_BASE_URL": "https://profile.test",
            "ANTHROPIC_MODEL": "m"}}
        result = build_settings(base, override, priv)
        self.assertEqual(result["env"]["ANTHROPIC_AUTH_TOKEN"], "profile-token")
        self.assertEqual(result["env"]["ANTHROPIC_BASE_URL"], "https://profile.test")
        # auth 覆盖同层 env（base 写了不同 token 但 profile 没有改，最终仍是 base 的 token）
        base_token = {"env": {"ANTHROPIC_AUTH_TOKEN": "base-token"}}
        result = build_settings(base_token, {"env": {}}, priv)
        self.assertEqual(result["env"]["ANTHROPIC_AUTH_TOKEN"], "base-token")
        self.assertEqual(result["env"]["ANTHROPIC_BASE_URL"], "https://private.test/")

        # 同 endpoint（仅尾部斜杠不同）不需要新 token
        same = build_settings({"env": {}}, {"env": {"ANTHROPIC_BASE_URL": "https://private.test"}}, priv)
        self.assertEqual(same["env"]["ANTHROPIC_BASE_URL"], "https://private.test")
        # 只换 URL 不给 TOKEN 报错
        with self.assertRaises(ValueError) as caught:
            build_settings({"env": {}}, {"env": {"ANTHROPIC_BASE_URL": "https://other.test"}}, priv)
        self.assertIn("ANTHROPIC_AUTH_TOKEN", str(caught.exception))
        with self.assertRaises(ValueError):
            build_settings({"env": {"ANTHROPIC_BASE_URL": "https://other.test"}}, {}, priv)
        # 同层同时给 URL+TOKEN 允许
        both = build_settings({"env": {}}, {"env": {
            "ANTHROPIC_BASE_URL": "https://other.test",
            "ANTHROPIC_AUTH_TOKEN": "other-token"}}, priv)
        self.assertEqual(both["env"]["ANTHROPIC_BASE_URL"], "https://other.test")
        self.assertEqual(both["env"]["ANTHROPIC_AUTH_TOKEN"], "other-token")
        # 不安全的键
        for unsafe in ({"hooks": {"__proto__": {"x": 1}}},
                       {"env": {"__proto__": "x"}}, {"constructor": 1}):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                build_settings({"env": {}}, unsafe, priv)
        with self.assertRaises(ValueError):
            deep_merge({"a": {"__proto__": 1}}, {})
        with self.assertRaises(ValueError):
            deep_merge({"a": 1}, {"b": [{"prototype": 1}]})
        self.assertEqual(deep_merge({"a": {"x": 1}}, {"a": {"y": 2}}), {"a": {"x": 1, "y": 2}})
        self.assertEqual(deep_merge({"a": [1, 2]}, {"a": [3]}), {"a": [3]})

    def test_model_settings_keeps_managed_and_declared_keys_and_extras(self):
        priv = {"ANTHROPIC_AUTH_TOKEN": "sk-test", "ANTHROPIC_BASE_URL": "https://x.test"}
        base = {"env": {"ATTR": "0", "ANTHROPIC_SMALL_FAST_MODEL": "fast"},
                "permissions": {"allow": []}, "language": "Chinese"}
        profile = {"model": "opus", "effortLevel": "high", "_ccSwitchProfile": "spoof",
                   "_ccSwitchManaged": {"env": {}},
                   "env": {"ANTHROPIC_MODEL": "opus-x", "EXTRA": "1", "ATTR": "override"},
                   "hooks": {"Stop": [{"hooks": ["a"]}]}}
        merged = build_settings(base, profile, priv)
        patch = model_settings(merged, profile)
        self.assertEqual(patch, {
            "env": {"ANTHROPIC_SMALL_FAST_MODEL": "fast", "ANTHROPIC_MODEL": "opus-x",
                    "EXTRA": "1", "ATTR": "override",
                    "ANTHROPIC_AUTH_TOKEN": "sk-test",
                    "ANTHROPIC_BASE_URL": "https://x.test"},
            "model": "opus", "effortLevel": "high",
            "hooks": {"Stop": [{"hooks": ["a"]}]}})
        self.assertNotIn("permissions", patch)
        self.assertNotIn("language", patch)
        self.assertNotIn("_ccSwitchProfile", patch)
        # base 未声明的普通 env 不进 patch
        base_only = {"env": {"BASE_ONLY": "1", "ANTHROPIC_MODEL": "base-model"}}
        profile_only = {"env": {"ANTHROPIC_MODEL": "over"}}
        patch = model_settings(build_settings(base_only, profile_only, priv), profile_only)
        self.assertNotIn("BASE_ONLY", patch["env"])
        # 无 model 时不写 model 顶层键
        env_only = {"env": {"ANTHROPIC_MODEL": "m"}}
        patch = model_settings(build_settings({}, env_only, priv), env_only)
        self.assertNotIn("model", patch)
        self.assertEqual(patch["env"]["ANTHROPIC_MODEL"], "m")
        with self.assertRaises(ValueError):
            model_settings({"env": {}}, {"hooks": json.loads('{"__proto__":{"x":1}}')})

    def test_load_profile_bundle_rejects_symlink_invalid_json_and_missing_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cc_dir = root / ".cc-switch"
            profiles = cc_dir / "profiles"
            write_json(cc_dir / "base.json", {"env": {"ATTR": "0"}}, bom=True)
            write_json(cc_dir / "private.json", {
                "ANTHROPIC_AUTH_TOKEN": "sk-test",
                "ANTHROPIC_BASE_URL": "https://api.test"})
            write_json(profiles / "good.json", {
                "env": {"ANTHROPIC_MODEL": "m", "ENABLE_TOOL_SEARCH": True}})
            merged, patch = load_profile_bundle(cc_dir, "good")
            self.assertEqual(merged["env"]["ANTHROPIC_MODEL"], "m")
            self.assertEqual(patch["env"]["ANTHROPIC_MODEL"], "m")
            self.assertEqual(patch["env"]["ENABLE_TOOL_SEARCH"], "true")
            self.assertEqual(patch["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-test")
            self.assertEqual(list_profiles(profiles), ["good"])

            # 非普通文件
            (profiles / "dir.json").mkdir()
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "dir")
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(list_profiles(profiles), ["good"])
            # profile 不存在
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "nope")
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("不存在或不可用：nope", caught.exception.message)
            # 符号链接（平台允许时）
            target = root / "outside.json"
            write_json(target, {"model": "secret-sentinel"})
            link = profiles / "link.json"
            try:
                os.symlink(target, link)
            except (OSError, NotImplementedError):
                link = None
            if link is not None:
                with self.assertRaises(SwitchError) as caught:
                    load_profile_bundle(cc_dir, "link")
                self.assertEqual(caught.exception.code, 400)
                self.assertNotIn("secret-sentinel", caught.exception.message)
                self.assertNotIn("link", list_profiles(profiles))
                link.unlink()
            else:
                self.assertTrue(True)
            # 损坏 JSON 不回显原文
            sentinel = "sk-secret-sentinel"
            write_json(profiles / "broken.json", {})
            (profiles / "broken.json").write_text(
                '{"env":{"ANTHROPIC_AUTH_TOKEN":"' + sentinel + '"', encoding="utf-8")
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "broken")
            self.assertEqual(caught.exception.code, 500)
            self.assertEqual(caught.exception.message, "cc-switch 配置无法解析")
            self.assertNotIn(sentinel, caught.exception.message)
            (profiles / "broken.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "broken")
            self.assertEqual(caught.exception.code, 400)
            # 缺失 private
            (cc_dir / "private.json").unlink()
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "good")
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("未初始化", caught.exception.message)
            self.assertNotIn(str(root), caught.exception.message)

    def test_profile_summary_and_model_options_never_expose_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cc_dir = Path(tmp) / ".cc-switch"
            profiles = cc_dir / "profiles"
            write_json(cc_dir / "base.json", {"env": {}})
            write_json(cc_dir / "private.json", {
                "ANTHROPIC_AUTH_TOKEN": "priv-secret-token",
                "ANTHROPIC_BASE_URL": "https://secret-endpoint.test/v1"})
            write_json(profiles / "glm.json", {
                "env": {
                    "ANTHROPIC_MODEL": "glm-main",
                    "OPUS_MODEL": "explicit-opus",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "ignored-opus",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "prefixed-sonnet",
                    "HAIKU_MODEL": "--bad",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ignored-invalid-fallback",
                    "FABLE_MODEL": "",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL": "prefixed-fable",
                    "CUSTOM_TOKEN": "custom-secret-token",
                    "ENABLE_TOOL_SEARCH": "true"},
                "effortLevel": "high"})
            summary = profile_summary(cc_dir, "glm")
            self.assertEqual(summary, {
                "name": "glm",
                "model_options": [
                    {"name": "Opus: explicit-opus", "model": "explicit-opus"},
                    {"name": "Sonnet: prefixed-sonnet", "model": "prefixed-sonnet"}],
                "default_model": "glm-main",
                "default_effort": "high"})
            serialized = json.dumps(summary, ensure_ascii=False)
            for secret in ("priv-secret-token", "custom-secret-token", "secret-endpoint",
                           "ENABLE_TOOL_SEARCH", "CUSTOM_TOKEN", "ANTHROPIC_AUTH_TOKEN"):
                self.assertNotIn(secret, serialized)
            write_json(profiles / "top.json", {
                "model": "opus", "env": {"ANTHROPIC_MODEL": "env-model"},
                "effortLevel": "ultra"})
            summary = profile_summary(cc_dir, "top")
            self.assertEqual(summary["default_model"], "opus")
            self.assertIsNone(summary["default_effort"])
            write_json(profiles / "invalid-model.json", {
                "model": "bad model", "env": {"ANTHROPIC_MODEL": "ok-model"}})
            self.assertEqual(profile_summary(cc_dir, "invalid-model")["default_model"], "ok-model")
            self.assertEqual(model_options_from_env({"SONNET_MODEL": "s"}), [
                {"name": "Sonnet: s", "model": "s"}])
            self.assertEqual(model_options_from_env(None), [])
            with self.assertRaises(SwitchError):
                profile_summary(cc_dir, "../bad")

    def test_redact_and_restore_secret_placeholders(self):
        original = {
            "model": "opus",
            "env": {
                "ANTHROPIC_AUTH_TOKEN": "sk-original",
                "ANTHROPIC_BASE_URL": "https://api.original.test/v1",
                "OPENAI_API_KEY": "key-original",
                "MY_SECRET": "secret-original",
                "DB_PASSWORD": "pass-original",
                "api_key": "lower-original",
                "ANTHROPIC_MODEL": "opus-x",
                "ENABLE_TOOL_SEARCH": "true"},
            "effortLevel": "high"}
        redacted = redact_settings_content(original)
        self.assertEqual(redacted["env"], {
            "ANTHROPIC_AUTH_TOKEN": KEEP_SECRET,
            "ANTHROPIC_BASE_URL": KEEP_SECRET,
            "OPENAI_API_KEY": KEEP_SECRET,
            "MY_SECRET": KEEP_SECRET,
            "DB_PASSWORD": KEEP_SECRET,
            "api_key": KEEP_SECRET,
            "ANTHROPIC_MODEL": "opus-x",
            "ENABLE_TOOL_SEARCH": "true"})
        self.assertEqual(redacted["model"], "opus")
        self.assertEqual(redacted["effortLevel"], "high")
        self.assertEqual(original["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")

        edited = json.loads(json.dumps(redacted))
        edited["env"]["OPENAI_API_KEY"] = "key-new"
        del edited["env"]["MY_SECRET"]
        restored = restore_secret_placeholders(edited, original)
        self.assertEqual(restored["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")
        self.assertEqual(restored["env"]["ANTHROPIC_BASE_URL"], "https://api.original.test/v1")
        self.assertEqual(restored["env"]["DB_PASSWORD"], "pass-original")
        self.assertEqual(restored["env"]["OPENAI_API_KEY"], "key-new")
        self.assertNotIn("MY_SECRET", restored["env"])
        self.assertEqual(edited["env"]["ANTHROPIC_AUTH_TOKEN"], KEEP_SECRET)
        self.assertEqual(original["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")

        with self.assertRaises(SwitchError) as caught:
            restore_secret_placeholders({"env": {"NEW_TOKEN": KEEP_SECRET}}, original)
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(caught.exception.message, "占位符没有可保留的原值")

        self.assertEqual(safe_url("https://api.example.com/v1"), "https://api.example.com/…")
        self.assertEqual(safe_url("https://api.example.com/"), "https://api.example.com")
        self.assertEqual(safe_url("https://api.example.com"), "https://api.example.com")
        self.assertEqual(safe_url("http://api.example.com:8080/secret/path"),
                         "http://api.example.com:8080/…")
        # 掩码 URL 丢用户信息，只保留 scheme/host/port
        self.assertEqual(safe_url("https://u:p@host.test/x"), "https://host.test/…")
        for bad in ("not a url", "ftp://x.test/a", "", None, "https:///x",
                    "https://host.test/\n"):
            self.assertEqual(safe_url(bad), "***", bad)
        self.assertNotIn("secret", safe_url("https://api.example.com/secret/path"))


class CCSwitchConstructorTests(unittest.TestCase):
    def test_init_paths_and_operation_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            claude_dir = root / "claude-config"
            home.mkdir()
            claude_dir.mkdir()
            project = root / "proj"
            project.mkdir()
            app = CCSwitch(claude_dir, home=home)
            self.assertEqual(app.home, home.resolve())
            self.assertEqual(app.config_dir, home.resolve() / ".cc-switch")
            self.assertEqual(app.profile_dir, home.resolve() / ".cc-switch" / "profiles")
            self.assertEqual(app.settings_path, home.resolve() / ".claude" / "settings.json")
            self.assertEqual(app.claude_dir, claude_dir.resolve())
            lock1 = app.operation(str(project))
            lock2 = app.operation(str(project).replace("\\", "/"))
            self.assertIs(lock1, lock2)
            if os.name == "nt":
                self.assertIs(lock1, app.operation(str(project).upper()))
            with self.assertRaises(SwitchError):
                app.operation("")


class CCSwitchOperationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.home / ".claude"
        self.cc_dir = self.home / ".cc-switch"
        self.profiles = self.cc_dir / "profiles"
        self.project = self.root / "project"
        self.project.mkdir()
        self.app = CCSwitch(self.config, home=self.home)
        self.settings_path = self.home / ".claude" / "settings.json"

    def init(self, token="sk-test-secret-token", base_url="https://api.custom.test/v1"):
        return self.app.init(token, base_url)

    def write_profile(self, name, data):
        return write_json(self.profiles / f"{name}.json", data)

    def local_settings(self, cwd=None):
        return (cwd or self.project) / ".claude" / "settings.local.json"

    def backups(self, prefix):
        directory = self.cc_dir / "backups"
        if not directory.is_dir():
            return []
        return sorted(directory.glob(prefix + ".*.bak"))

    def test_init_creates_base_private_templates_and_requires_confirm_on_replace(self):
        result = self.init(token="sk-init-secret-token", base_url="https://api.init.test/v1")
        self.assertEqual(result, ["glm", "gpt", "kimi"])
        self.assertEqual(json.loads((self.cc_dir / "base.json").read_text("utf-8")),
                         {"env": {}})
        private = json.loads((self.cc_dir / "private.json").read_text("utf-8"))
        self.assertEqual(private, {"ANTHROPIC_AUTH_TOKEN": "sk-init-secret-token",
                                   "ANTHROPIC_BASE_URL": "https://api.init.test/v1"})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.cc_dir / "private.json").st_mode), 0o600)
        for name in ("glm", "gpt", "kimi"):
            template = json.loads((cc_switch.TEMPLATES_DIR / "profiles" / f"{name}.json")
                                  .read_text("utf-8"))
            self.assertEqual(json.loads((self.profiles / f"{name}.json").read_text("utf-8")),
                             template)
        manifest = json.loads((self.cc_dir / "profiles.manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["version"], 2)
        self.assertEqual(sorted(manifest["profiles"]), ["glm", "gpt", "kimi"])
        self.assertFalse((self.cc_dir / "state.json").exists())
        self.assertFalse(self.settings_path.exists())

        status = self.app.status(None)
        self.assertTrue(status["initialized"])
        self.assertEqual(status["profiles"], ["glm", "gpt", "kimi"])
        self.assertEqual(status["builtin_profiles"], ["glm", "gpt", "kimi"])
        self.assertTrue(status["env_available"])
        self.assertTrue(status["available"])
        self.assertIsNone(status["reason"])
        self.assertTrue(status["token_set"])
        self.assertEqual(status["base_url"], "https://api.init.test/…")
        serialized = json.dumps(status, ensure_ascii=False)
        for secret in ("sk-init-secret-token", "api.init.test/v1"):
            self.assertNotIn(secret, serialized)

        with self.assertRaises(SwitchError) as caught:
            self.init(token="sk-replacement-token", base_url="https://api.other.test")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(json.loads((self.cc_dir / "private.json").read_text("utf-8"))
                         ["ANTHROPIC_AUTH_TOKEN"], "sk-init-secret-token")
        self.assertEqual(self.backups("private.json"), [])

        with self.assertRaises(SwitchError) as caught:
            self.app.init("bad token\nline", "https://api.other.test", confirm=True)
        self.assertEqual(caught.exception.code, 400)
        self.assertNotIn("bad token", caught.exception.message)

        result = self.app.init("sk-replacement-token", "https://api.other.test",
                               confirm=True)
        self.assertEqual(result, ["glm", "gpt", "kimi"])
        self.assertEqual(json.loads((self.cc_dir / "private.json").read_text("utf-8")),
                         {"ANTHROPIC_AUTH_TOKEN": "sk-replacement-token",
                          "ANTHROPIC_BASE_URL": "https://api.other.test"})
        backups = self.backups("private.json")
        self.assertEqual(len(backups), 1)
        self.assertIn("sk-init-secret-token", backups[0].read_text("utf-8"))
        self.assertEqual(json.loads((self.cc_dir / "base.json").read_text("utf-8")),
                         {"env": {}})
        # 空 base_url 使用默认端点
        self.app.init("sk-default-url", "", confirm=True)
        self.assertEqual(json.loads((self.cc_dir / "private.json").read_text("utf-8"))
                         ["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")

    def test_init_validates_existing_base_and_lock(self):
        lock = self.cc_dir / ".write-lock"
        self.cc_dir.mkdir(parents=True)
        lock.mkdir()
        with self.assertRaises(SwitchError) as caught:
            self.init()
        self.assertEqual(caught.exception.code, 503)
        self.assertIn(str(lock), caught.exception.message)
        self.assertTrue(lock.is_dir())
        lock.rmdir()
        # 已有损坏 base 时拒绝，不覆盖
        self.cc_dir.joinpath("base.json").write_text('{"env":{"A":"secret-base"',
                                                     encoding="utf-8")
        with self.assertRaises(SwitchError) as caught:
            self.init()
        self.assertEqual(caught.exception.code, 500)
        self.assertEqual(caught.exception.message, "cc-switch 配置无法解析")
        self.assertNotIn("secret-base", caught.exception.message)
        self.assertEqual(self.cc_dir.joinpath("base.json").read_text("utf-8"),
                         '{"env":{"A":"secret-base"')
        self.assertFalse((self.cc_dir / "private.json").exists())
        self.assertFalse(lock.exists())

    def test_sync_preserves_modified_conflicts_and_retired_profiles(self):
        self.init()
        # 修改 built-in glm，删除 kimi，再加入自定义 profile
        self.write_profile("glm", {"model": "user-modified"})
        self.write_profile("custom", {"model": "custom"})
        (self.profiles / "kimi.json").unlink()
        result = self.app.sync()
        self.assertIn("glm", result["preserved"])
        self.assertNotIn("glm", result["synced"])
        self.assertNotIn("glm", result["changed"])
        self.assertEqual(json.loads((self.profiles / "glm.json").read_text("utf-8")),
                         {"model": "user-modified"})
        self.assertIn("gpt", result["synced"])
        self.assertIn("kimi", result["synced"])
        self.assertEqual(result["changed"], ["kimi"])
        manifest = json.loads((self.cc_dir / "profiles.manifest.json").read_text("utf-8"))
        self.assertEqual(sorted(manifest["profiles"]), ["gpt", "kimi"])
        self.assertEqual(json.loads((self.profiles / "custom.json").read_text("utf-8")),
                         {"model": "custom"})
        before = {p.name: p.read_bytes() for p in self.profiles.glob("*.json")}
        again = self.app.sync()
        self.assertEqual(again["changed"], [])
        self.assertEqual({p.name: p.read_bytes() for p in self.profiles.glob("*.json")},
                         before)

        # 名字大小写冲突（现有 GLM 与内置 glm 冲突）
        self.write_profile("glm", {"model": "conflict"})
        (self.profiles / "glm.json").unlink()
        self.write_profile("GLM", {"model": "case-conflict"})
        result = self.app.sync()
        self.assertIn("glm", result["preserved"])
        self.assertEqual(json.loads((self.profiles / "GLM.json").read_text("utf-8")),
                         {"model": "case-conflict"})

        # 旧 manifest 数组和退役 profile 保留
        write_json(self.cc_dir / "profiles.manifest.json", ["glm", "retired"])
        self.write_profile("retired", {"model": "retired"})
        (self.profiles / "GLM.json").unlink()
        template = cc_switch.TEMPLATES_DIR / "profiles" / "gpt.json"
        (self.profiles / "gpt.json").write_bytes(template.read_bytes())
        result = self.app.sync()
        self.assertIn("retired", list_profiles(self.profiles))
        self.assertNotIn("retired", result["synced"])
        self.assertIn("glm", result["changed"])
        manifest = json.loads((self.cc_dir / "profiles.manifest.json").read_text("utf-8"))
        self.assertNotIn("retired", manifest["profiles"])
        self.assertIn("glm", manifest["profiles"])
        # 损坏的 manifest 容错并重建
        (self.cc_dir / "profiles.manifest.json").write_text('{not json', encoding="utf-8")
        result = self.app.sync()
        self.assertIn("glm", result["synced"])
        manifest = json.loads((self.cc_dir / "profiles.manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["version"], 2)
        self.assertIn("glm", manifest["profiles"])
        self.assertTrue((self.cc_dir / "private.json").exists())

    def test_profile_create_edit_roundtrip_placeholder_revision_and_delete(self):
        self.init()
        content = {"model": "sonnet", "env": {
            "ANTHROPIC_MODEL": "custom-model",
            "OPUS_MODEL": "custom-opus",
            "ANTHROPIC_AUTH_TOKEN": "sk-custom-secret",
            "OPENAI_API_KEY": "key-secret",
            "ANTHROPIC_BASE_URL": "https://custom.endpoint.test",
            "ENABLE_TOOL_SEARCH": "true"}, "effortLevel": "high"}
        created = self.app.profile_save("custom", json.dumps(content), create=True)
        self.assertEqual(created["name"], "custom")
        self.assertFalse(created["builtin"])
        self.assertEqual(created["content"]["env"]["ANTHROPIC_AUTH_TOKEN"], KEEP_SECRET)
        self.assertEqual(created["content"]["env"]["OPENAI_API_KEY"], KEEP_SECRET)
        self.assertEqual(created["content"]["env"]["ANTHROPIC_BASE_URL"], KEEP_SECRET)
        self.assertEqual(created["content"]["env"]["ANTHROPIC_MODEL"], "custom-model")
        self.assertNotIn("sk-custom-secret", json.dumps(created))
        self.assertRegex(created["revision"], r"^[a-f0-9]{64}$")
        on_disk = json.loads((self.profiles / "custom.json").read_text("utf-8"))
        self.assertEqual(on_disk["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-custom-secret")
        self.assertEqual(on_disk["env"]["OPENAI_API_KEY"], "key-secret")

        edited = self.app.profile_edit("custom")
        self.assertEqual(edited, created)
        summary = self.app.profile_summary("custom")
        self.assertEqual(summary["name"], "custom")
        self.assertFalse(summary["builtin"])
        self.assertEqual(summary["default_model"], "sonnet")
        self.assertEqual(summary["default_effort"], "high")
        self.assertIn({"name": "Opus: custom-opus", "model": "custom-opus"},
                      summary["model_options"])
        self.assertNotIn("sk-custom-secret", json.dumps(summary))

        # 原样回存保留占位符对应 token
        same = self.app.profile_save("custom", edited["content"], create=False,
                                     revision=edited["revision"])
        self.assertEqual(json.loads((self.profiles / "custom.json").read_text("utf-8")),
                         on_disk)
        self.assertEqual(same["revision"], edited["revision"])
        # 改 token / 新增明文，旧值替换
        changed = same["content"]
        changed["env"]["ANTHROPIC_AUTH_TOKEN"] = "sk-new-token"
        changed["env"]["NEW_SECRET"] = "new-secret"
        updated = self.app.profile_save("custom", changed, create=False,
                                        revision=same["revision"])
        on_disk = json.loads((self.profiles / "custom.json").read_text("utf-8"))
        self.assertEqual(on_disk["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-new-token")
        self.assertEqual(on_disk["env"]["OPENAI_API_KEY"], "key-secret")
        self.assertEqual(on_disk["env"]["NEW_SECRET"], "new-secret")
        # revision 冲突
        before = (self.profiles / "custom.json").read_bytes()
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_save("custom", updated["content"], create=False,
                                  revision=same["revision"])
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(caught.exception.message, "配置已被外部修改，请刷新后重试")
        self.assertEqual((self.profiles / "custom.json").read_bytes(), before)
        # 占位符没有旧值
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_save("custom", {"env": {"NEW_API_KEY": KEEP_SECRET}},
                                  create=False, revision=updated["revision"])
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(caught.exception.message, "占位符没有可保留的原值")
        # 创建已存在/非法名称/非法内容
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_save("custom", {"model": "sonnet"}, create=True)
        self.assertEqual(caught.exception.code, 400)
        for bad_name in ("../x", "con", "", "a/b"):
            with self.subTest(bad_name=bad_name), self.assertRaises(SwitchError) as caught:
                self.app.profile_save(bad_name, {"model": "sonnet"}, create=True)
            self.assertEqual(caught.exception.code, 400)
        secret = "secret-invalid-content"
        for bad in ("{not json " + secret, "[]", {"env": {"A": secret + "\x00"}},
                    {"env": {"A": True}}, {"env": {"__proto__": secret}},
                    {"model": ""}):
            with self.subTest(bad=bad), self.assertRaises(SwitchError) as caught:
                self.app.profile_save("bad", bad, create=True)
            self.assertEqual(caught.exception.code, 400)
            self.assertNotIn(secret, caught.exception.message)
        self.assertFalse((self.profiles / "bad.json").exists())
        # 编辑内置 profile 允许，删除内置拒绝
        builtin_edit = self.app.profile_edit("glm")
        self.assertTrue(builtin_edit["builtin"])
        self.assertEqual(builtin_edit["content"]["env"]["ANTHROPIC_MODEL"], "glm-5.4[1m]")
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_delete("glm")
        self.assertEqual(caught.exception.code, 400)
        self.assertTrue((self.profiles / "glm.json").exists())
        self.app.profile_delete("custom")
        self.assertFalse((self.profiles / "custom.json").exists())
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_delete("custom")
        self.assertEqual(caught.exception.code, 404)
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_edit("nope")
        self.assertEqual(caught.exception.code, 404)
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_summary("nope")
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("不存在或不可用：nope", caught.exception.message)
        self.assertTrue(self.app.profile_summary("glm")["builtin"])

    def test_base_get_save_redacts_and_validates(self):
        self.init()
        initial = self.app.base_get()
        self.assertEqual(initial["content"], {"env": {}})
        self.assertRegex(initial["revision"], r"^[a-f0-9]{64}$")
        content = {
            "model": "sonnet",
            "env": {
                "ANTHROPIC_AUTH_TOKEN": "sk-base-secret",
                "ANTHROPIC_BASE_URL": "https://base.endpoint.test/v1",
                "SOME_API_KEY": "base-key-secret",
                "ATTR": "0"},
            "permissions": {"allow": ["Read"]}}
        saved = self.app.base_save(content, initial["revision"])
        self.assertRegex(saved["revision"], r"^[a-f0-9]{64}$")
        self.assertNotEqual(saved["revision"], initial["revision"])
        backups = self.backups("base.json")
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text("utf-8")), {"env": {}})
        current = self.app.base_get()
        self.assertEqual(current["content"]["env"]["ANTHROPIC_AUTH_TOKEN"], KEEP_SECRET)
        self.assertEqual(current["content"]["env"]["ANTHROPIC_BASE_URL"], KEEP_SECRET)
        self.assertEqual(current["content"]["env"]["SOME_API_KEY"], KEEP_SECRET)
        self.assertEqual(current["content"]["env"]["ATTR"], "0")
        self.assertEqual(current["content"]["permissions"], {"allow": ["Read"]})
        self.assertNotIn("base-secret", json.dumps(current))
        self.assertNotIn("base.endpoint.test", json.dumps(current))
        on_disk = json.loads((self.cc_dir / "base.json").read_text("utf-8"))
        self.assertEqual(on_disk["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-base-secret")
        self.assertEqual(on_disk["env"]["SOME_API_KEY"], "base-key-secret")

        # 占位符回填 + 修改一个值
        edited = current["content"]
        edited["env"]["ANTHROPIC_AUTH_TOKEN"] = "sk-base-new"
        restored = self.app.base_save(json.dumps(edited), current["revision"])
        self.assertRegex(restored["revision"], r"^[a-f0-9]{64}$")
        on_disk = json.loads((self.cc_dir / "base.json").read_text("utf-8"))
        self.assertEqual(on_disk["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-base-new")
        self.assertEqual(on_disk["env"]["SOME_API_KEY"], "base-key-secret")
        self.assertEqual(on_disk["env"]["ANTHROPIC_BASE_URL"], "https://base.endpoint.test/v1")
        self.assertEqual(len(self.backups("base.json")), 2)

        before = (self.cc_dir / "base.json").read_bytes()
        with self.assertRaises(SwitchError) as caught:
            self.app.base_save({"env": {}}, current["revision"])
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(caught.exception.message, "配置已被外部修改，请刷新后重试")
        secret = "secret-base-invalid"
        for bad in ("{bad " + secret, "[]", {"env": {"A": secret + "\x00"}},
                    {"env": {"A": 1}}, {"model": ""}, {"env": {"__proto__": secret}},
                    {"env": {"NEW_API_KEY": KEEP_SECRET}}):
            with self.subTest(bad=bad), self.assertRaises(SwitchError) as caught:
                self.app.base_save(bad, restored["revision"])
            self.assertEqual(caught.exception.code, 400)
            self.assertNotIn(secret, caught.exception.message)
        self.assertEqual((self.cc_dir / "base.json").read_bytes(), before)

    def test_apply_global_cleans_managed_fields_and_preserves_user_edits(self):
        self.init()
        self.write_profile("one", {
            "model": "sonnet", "effortLevel": "high",
            "env": {"ANTHROPIC_MODEL": "m1", "ENABLE_TOOL_SEARCH": "true"}})
        self.write_profile("two", {"model": "opus",
                                   "env": {"ANTHROPIC_MODEL": "m2"}})
        self.write_profile("nomodel", {"env": {"ANTHROPIC_MODEL": "m3"}})
        self.config.mkdir(parents=True)
        self.settings_path.write_text(json.dumps({
            "permissions": {"allow": ["Read"]},
            "env": {"USER_KEY": "u"},
            "model": "old"}), encoding="utf-8")
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_global("one", confirm=False)
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(json.loads(self.settings_path.read_text("utf-8"))["model"], "old")

        result = self.app.apply_global("one", confirm=True)
        self.assertTrue(result["backed_up"])
        self.assertTrue(Path(result["backup_path"]).exists())
        self.assertTrue(Path(result["backup_path"]).parent == self.cc_dir / "backups")
        self.assertEqual(json.loads(Path(result["backup_path"]).read_text("utf-8"))["model"],
                         "old")
        self.assertEqual(result["retained"], [])
        self.assertTrue(result["message"])
        self.assertEqual(result["profiles"], ["glm", "gpt", "kimi", "nomodel", "one", "two"])
        settings = json.loads(self.settings_path.read_text("utf-8"))
        self.assertEqual(settings["model"], "sonnet")
        self.assertEqual(settings["effortLevel"], "high")
        self.assertEqual(settings["permissions"], {"allow": ["Read"]})
        self.assertEqual(settings["env"]["USER_KEY"], "u")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "m1")
        self.assertEqual(settings["env"]["ENABLE_TOOL_SEARCH"], "true")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-test-secret-token")
        self.assertEqual(settings["env"]["ANTHROPIC_BASE_URL"], "https://api.custom.test/v1")
        self.assertEqual(settings["_ccSwitchProfile"], "one")
        self.assertIn("env", settings["_ccSwitchManaged"])
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", settings["_ccSwitchManaged"]["env"])
        self.assertNotIn("ANTHROPIC_BASE_URL", settings["_ccSwitchManaged"]["env"])
        self.assertIn("ANTHROPIC_MODEL", settings["_ccSwitchManaged"]["env"])
        self.assertEqual(json.loads((self.cc_dir / "state.json").read_text("utf-8")),
                         {"activeProfile": "one"})

        # 第二次切换：未改动的受管字段被清除，用户字段保留
        result = self.app.apply_global("two", confirm=True)
        settings = json.loads(self.settings_path.read_text("utf-8"))
        self.assertEqual(settings["model"], "opus")
        self.assertNotIn("effortLevel", settings)
        self.assertNotIn("ENABLE_TOOL_SEARCH", settings["env"])
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "m2")
        self.assertEqual(settings["env"]["USER_KEY"], "u")
        self.assertEqual(settings["_ccSwitchProfile"], "two")
        self.assertEqual(result["retained"], [])
        self.assertEqual(json.loads((self.cc_dir / "state.json").read_text("utf-8")),
                         {"activeProfile": "two"})
        self.assertEqual(len(self.backups("settings.json")), 2)

        # 用户手动改过的受管字段保留并进入 retained
        self.app.apply_global("one", confirm=True)
        settings = json.loads(self.settings_path.read_text("utf-8"))
        settings["effortLevel"] = "max"
        settings["env"]["ENABLE_TOOL_SEARCH"] = "false"
        settings["model"] = "user-model"
        self.settings_path.write_text(json.dumps(settings), encoding="utf-8")
        result = self.app.apply_global("nomodel", confirm=True)
        self.assertIn("ENABLE_TOOL_SEARCH", result["retained"])
        self.assertIn("effortLevel", result["retained"])
        self.assertIn("model", result["retained"])
        settings = json.loads(self.settings_path.read_text("utf-8"))
        self.assertEqual(settings["effortLevel"], "max")
        self.assertEqual(settings["env"]["ENABLE_TOOL_SEARCH"], "false")
        self.assertEqual(settings["model"], "user-model")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "m3")
        # 自定义 claude_dir 时禁用
        custom = CCSwitch(self.root / "other-config", home=self.home)
        with self.assertRaises(SwitchError) as caught:
            custom.apply_global("one", confirm=True)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("CLAUDE_CONFIG_DIR", caught.exception.message)

    def _git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              check=False, timeout=20)

    @unittest.skipUnless(shutil.which("git"), "需要 git")
    def test_apply_local_requires_git_ignore_and_revision_and_verifies_marker(self):
        git_config = self.root / "empty-gitconfig"
        git_config.write_text("", encoding="utf-8")
        env_patch = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(git_config), "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.root), "USERPROFILE": str(self.root)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.init()
        self.write_profile("custom", {"model": "sonnet",
                                      "env": {"ANTHROPIC_MODEL": "local-model"}})
        target = self.local_settings()
        proc = self._git("init", "-q")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "custom", "absent", confirm=True)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("忽略", caught.exception.message)
        self.assertFalse(target.exists())
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "custom", "absent", confirm=False)
        self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "missing", "absent", confirm=True)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("不存在或不可用：missing", caught.exception.message)
        self.assertFalse(target.exists())

        # 加入忽略规则后可写入
        (self.project / ".gitignore").write_text(".claude/settings.local.json\n",
                                                 encoding="utf-8")
        result = self.app.apply_local(str(self.project), "custom", "absent", confirm=True)
        self.assertFalse(result["backed_up"])
        self.assertIsNone(result["backup_path"])
        self.assertEqual(result["retained"], [])
        self.assertEqual(result["current_profile"], "custom")
        self.assertEqual(result["target_cwd"], str(self.project.resolve()))
        self.assertEqual(result["target_path"], str(target.resolve()))
        self.assertNotEqual(result["revision"], "absent")
        settings = json.loads(target.read_text("utf-8"))
        self.assertEqual(settings["_ccSwitchProfile"], "custom")
        self.assertEqual(settings["model"], "sonnet")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "local-model")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-test-secret-token")
        self.assertFalse((self.cc_dir / "state.json").exists())

        # revision 不符 / 确认
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "custom", "absent", confirm=True)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(caught.exception.message, "目标配置已变化，请刷新后重新确认")
        revision = result["revision"]
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "custom", revision, confirm=False)
        self.assertEqual(caught.exception.code, 400)

        # 已有文件备份后覆盖
        old = target.read_bytes()
        result = self.app.apply_local(str(self.project), "glm", revision, confirm=True)
        self.assertTrue(result["backed_up"])
        self.assertTrue(Path(result["backup_path"]).exists())
        self.assertEqual(Path(result["backup_path"]).read_bytes(), old)
        self.assertEqual(json.loads(target.read_text("utf-8"))["_ccSwitchProfile"], "glm")
        self.assertEqual(json.loads(target.read_text("utf-8"))["env"]["ANTHROPIC_MODEL"],
                         "glm-5.4[1m]")
        self.assertEqual(len(self.backups("settings.local.json")), 1)

        # 被 Git 跟踪时拒绝
        self.assertEqual(self._git("add", "-f", ".claude/settings.local.json").returncode, 0)
        before = target.read_bytes()
        with self.assertRaises(SwitchError) as caught:
            self.app.apply_local(str(self.project), "custom", result["revision"],
                                 confirm=True)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("跟踪", caught.exception.message)
        self.assertEqual(target.read_bytes(), before)

        # 写后校验 profile 标记失败
        (self.project / ".gitignore").write_text(".claude/settings.local.json\n",
                                                 encoding="utf-8")
        self._git("rm", "--cached", "-q", ".claude/settings.local.json")
        original_write = cc_switch._write_json

        def wrong_write(file, data):
            altered = dict(data)
            altered["_ccSwitchProfile"] = "wrong-marker"
            return original_write(file, altered)

        with patch("cc_switch._write_json", side_effect=wrong_write):
            with self.assertRaises(SwitchError) as caught:
                self.app.apply_local(str(self.project), "custom", result["revision"],
                                     confirm=True)
        self.assertEqual(caught.exception.code, 500)
        self.assertIn("校验", caught.exception.message)

        # 符号链接目标拒绝
        link_target = self.root / "outside-settings.json"
        link_target.write_text("{}", encoding="utf-8")
        other = self.root / "link-project"
        (other / ".claude").mkdir(parents=True)
        try:
            os.symlink(link_target, other / ".claude" / "settings.local.json")
        except (OSError, NotImplementedError):
            pass
        else:
            with self.assertRaises(SwitchError) as caught:
                self.app.apply_local(str(other), "custom", "absent", confirm=True)
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("符号链接", caught.exception.message)

        # 没有 .git 目录时不要求忽略（与 cc-switch 一致）
        plain = self.root / "plain-project"
        plain.mkdir()
        result = self.app.apply_local(str(plain), "custom", "absent", confirm=True)
        self.assertEqual(json.loads((plain / ".claude" / "settings.local.json")
                                    .read_text("utf-8"))["_ccSwitchProfile"], "custom")

    def test_status_masks_secrets_and_available_respects_claude_config_dir(self):
        # 未初始化
        status = self.app.status(None)
        self.assertFalse(status["initialized"])
        self.assertFalse(status["env_available"])
        self.assertFalse(status["available"])
        self.assertIn("未初始化", status["reason"])
        self.assertFalse(status["token_set"])
        self.assertIsNone(status["base_url"])
        self.assertEqual(status["profiles"], [])
        self.assertEqual(status["builtin_profiles"], [])
        self.assertIn("global_view", status)
        for key in ("scope", "source_path", "profile", "model", "base_url", "token_set"):
            self.assertIn(key, status["global_view"])
        self.assertEqual(self.app.env_available()[0], False)
        self.assertIn("未初始化", self.app.env_available()[1])
        with_cwd = self.app.status(str(self.project))
        self.assertEqual(with_cwd["target_cwd"], str(self.project.resolve()))
        self.assertEqual(with_cwd["revision"], "absent")
        self.assertIsNone(with_cwd["current_profile"])
        self.assertEqual(with_cwd["model_options"], [])
        self.assertIn("target_path", with_cwd)

        # 初始化后自定义 claude_dir 仍禁用 global/local，但 env 可用
        self.app.init("sk-status-secret", "https://api.secret-host.test/secret-path?v=1")
        custom = CCSwitch(self.root / "other-config", home=self.home)
        status = custom.status(None)
        self.assertTrue(status["initialized"])
        self.assertEqual(status["profiles"], ["glm", "gpt", "kimi"])
        self.assertTrue(status["env_available"])
        self.assertFalse(status["available"])
        self.assertIn("CLAUDE_CONFIG_DIR", status["reason"])
        self.assertEqual(custom.env_available(), (True, None))
        self.assertEqual(custom.status(str(self.project))["available"], False)

        status = self.app.status(str(self.project))
        self.assertTrue(status["available"])
        self.assertIsNone(status["reason"])
        self.assertEqual(status["base_url"], "https://api.secret-host.test/…")
        self.assertTrue(status["token_set"])
        serialized = json.dumps(status, ensure_ascii=False)
        for secret in ("sk-status-secret", "secret-path", "v=1"):
            self.assertNotIn(secret, serialized)

        # local 模型选项只从 local 设置读，不读 profile/global，异常优雅跳过
        self.config.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps({"env": {
            "OPUS_MODEL": "global-opus", "ANTHROPIC_AUTH_TOKEN": "global-secret"}}),
            encoding="utf-8")
        target = self.local_settings()
        target.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.app.status(str(self.project))["model_options"], [])
        target.write_text(json.dumps({
            "_ccSwitchProfile": "safe",
            "env": {"OPUS_MODEL": "local-opus", "SONNET_MODEL": "local-sonnet",
                    "HAIKU_MODEL": 7,
                    "ANTHROPIC_DEFAULT_FABLE_MODEL": "local-fable",
                    "ANTHROPIC_AUTH_TOKEN": "local-secret"},
            "endpoint": "https://endpoint-sentinel.invalid"}), encoding="utf-8")
        result = self.app.status(str(self.project))
        self.assertEqual(result["model_options"], [
            {"name": "Opus: local-opus", "model": "local-opus"},
            {"name": "Sonnet: local-sonnet", "model": "local-sonnet"},
            {"name": "Fable: local-fable", "model": "local-fable"}])
        self.assertEqual(result["current_profile"], "safe")
        serialized = json.dumps(result, ensure_ascii=False)
        for secret in ("local-secret", "endpoint-sentinel", "global-secret", "global-opus"):
            self.assertNotIn(secret, serialized)
        for contents in ("not json", "[]", "{}", '{"env":[]}', '{"env": 5}'):
            target.write_text(contents, encoding="utf-8")
            self.assertEqual(self.app.status(str(self.project))["model_options"], [])

        # global_view 分层解析与 (mixed)/(modified)/(unknown)
        self.settings_path.write_text(json.dumps({
            "_ccSwitchProfile": "glm", "model": "global-model",
            "env": {"ANTHROPIC_BASE_URL": "https://global.test/v1",
                    "ANTHROPIC_AUTH_TOKEN": "global-token"}}), encoding="utf-8")
        view = self.app.status(None)["global_view"]
        self.assertEqual(view["scope"], "global")
        self.assertEqual(view["source_path"], str(self.settings_path))
        self.assertEqual(view["profile"], "glm")
        self.assertEqual(self.app.active_profile(None), "glm")
        self.assertEqual(view["model"], "global-model")
        self.assertEqual(view["base_url"], "https://global.test/…")
        self.assertTrue(view["token_set"])
        self.assertNotIn("global-token", json.dumps(view))
        project_settings = self.project / ".claude" / "settings.json"
        project_settings.parent.mkdir(parents=True, exist_ok=True)
        project_settings.write_text(json.dumps({"model": "project-model"}),
                                    encoding="utf-8")
        target.write_text("{}", encoding="utf-8")
        view = self.app.status(str(self.project))["global_view"]
        self.assertEqual(view["scope"], "project")
        self.assertEqual(view["source_path"], str(project_settings))
        self.assertEqual(view["profile"], "(mixed)")
        self.assertEqual(view["model"], "project-model")
        local_data = {
            "_ccSwitchProfile": "local-profile", "model": "local-model",
            "env": {"ANTHROPIC_BASE_URL": "https://local.test",
                    "ANTHROPIC_AUTH_TOKEN": "local-token",
                    "ANTHROPIC_MODEL": "local-env-model"}}
        target.write_text(json.dumps(local_data), encoding="utf-8")
        # 本层覆盖了所有受管 env 键和 model，不再 mixed
        project_settings.unlink()
        view = self.app.status(str(self.project))["global_view"]
        self.assertEqual(view["scope"], "local")
        self.assertEqual(view["source_path"], str(target))
        self.assertEqual(view["profile"], "local-profile")
        self.assertEqual(self.app.active_profile(str(self.project)), "local-profile")
        self.assertEqual(view["model"], "local-model")
        self.assertEqual(view["base_url"], "https://local.test")
        self.assertTrue(view["token_set"])
        # 只有无关字段的 local settings 且没有其它层 -> (unknown)
        self.settings_path.unlink()
        target.write_text(json.dumps({"permissions": {}}), encoding="utf-8")
        view = self.app.status(str(self.project))["global_view"]
        self.assertEqual(view["scope"], "local")
        self.assertEqual(view["profile"], "(unknown)")
        self.assertIsNone(view["model"])
        # managed 摘要不匹配 -> (modified)
        self.app.apply_global("glm", confirm=True)
        settings = json.loads(self.settings_path.read_text("utf-8"))
        settings["model"] = "edited-model"
        self.settings_path.write_text(json.dumps(settings), encoding="utf-8")
        target.unlink()
        view = self.app.status(None)["global_view"]
        self.assertEqual(view["profile"], "(modified)")
        self.assertIsNone(self.app.active_profile(None))

    def test_env_settings_missing_profile_and_uninitialized_errors(self):
        with self.assertRaises(SwitchError) as caught:
            self.app.load_env_settings("glm")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(caught.exception.message, "cc-switch 未初始化")
        self.init()
        patch = self.app.load_env_settings("glm")
        self.assertEqual(patch["env"]["ANTHROPIC_MODEL"], "glm-5.4[1m]")
        self.assertEqual(patch["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-test-secret-token")
        self.assertEqual(patch["env"]["ANTHROPIC_BASE_URL"], "https://api.custom.test/v1")
        self.assertEqual(patch["effortLevel"], "high")
        with self.assertRaises(SwitchError) as caught:
            self.app.load_env_settings("missing")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(caught.exception.message,
                         "cc-switch profile 不存在或不可用：missing")
        with self.assertRaises(SwitchError) as caught:
            self.app.load_env_settings("../bad")
        self.assertEqual(caught.exception.code, 400)
        # profile 里跨端点但没带 token -> 400 固定错误
        self.write_profile("cross", {"env": {"ANTHROPIC_BASE_URL": "https://other.test"}})
        with self.assertRaises(SwitchError) as caught:
            self.app.load_env_settings("cross")
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("ANTHROPIC_AUTH_TOKEN", caught.exception.message)

    def test_profiles_named_base_private_do_not_confuse_bundle_directory(self):
        self.init()
        self.write_profile("base", {"env": {"ANTHROPIC_MODEL": "base-model"}})
        self.write_profile("private", {"env": {"ANTHROPIC_MODEL": "private-model"}})
        self.assertEqual(self.app.profile_summary("base")["default_model"], "base-model")
        self.assertEqual(self.app.profile_summary("private")["default_model"], "private-model")
        self.assertEqual(self.app.load_env_settings("glm")["env"]["ANTHROPIC_MODEL"],
                         "glm-5.4[1m]")
        self.assertEqual(profile_summary(self.cc_dir, "base")["default_model"], "base-model")
        self.assertEqual(profile_summary(self.profiles, "base")["default_model"], "base-model")

    def test_profile_summary_cache_invalidates_on_file_change_and_mutation(self):
        self.init()
        real = cc_switch.load_profile_bundle
        calls = []

        def wrapped(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)

        with patch.object(cc_switch, "load_profile_bundle", side_effect=wrapped):
            first = self.app.profile_summary("glm")
            second = self.app.profile_summary("glm")
            self.assertEqual(len(calls), 1)
            self.assertEqual(first, second)
            first["model_options"].append({"name": "Mutated: x", "model": "x"})
            self.assertNotIn({"name": "Mutated: x", "model": "x"},
                             self.app.profile_summary("glm")["model_options"])
            self.write_profile("custom", {"env": {"ANTHROPIC_MODEL": "m1"}})
            self.assertEqual(self.app.profile_summary("custom")["default_model"], "m1")
            self.assertEqual(len(calls), 2)
            revision = self.app.profile_edit("custom")["revision"]
            self.app.profile_save("custom", {"env": {"ANTHROPIC_MODEL": "m2-value"}},
                                  revision=revision)
            self.assertEqual(self.app.profile_summary("custom")["default_model"], "m2-value")
            self.assertEqual(len(calls), 3)

    def test_partial_private_status_and_preserve_base_url_on_replace(self):
        self.cc_dir.mkdir(parents=True)
        write_json(self.cc_dir / "private.json", {
            "ANTHROPIC_AUTH_TOKEN": "old-secret-token",
            "ANTHROPIC_BASE_URL": "https://custom.example/v1"})
        status = self.app.status(None)
        self.assertFalse(status["initialized"])
        self.assertTrue(status["private_exists"])
        self.assertTrue(status["token_set"])
        self.assertFalse(status["available"])
        with self.assertRaises(SwitchError) as caught:
            self.app.init("new-secret-token", "")
        self.assertEqual(caught.exception.code, 400)
        self.app.init("new-secret-token", "", confirm=True, preserve_base_url=True)
        private = json.loads((self.cc_dir / "private.json").read_text("utf-8"))
        self.assertEqual(private["ANTHROPIC_AUTH_TOKEN"], "new-secret-token")
        self.assertEqual(private["ANTHROPIC_BASE_URL"], "https://custom.example/v1")
        self.assertTrue((self.cc_dir / "base.json").is_file())
        self.assertTrue((self.profiles / "glm.json").is_file())
        self.assertTrue(self.app.status(None)["initialized"])
        self.app.init("newer-secret-token", "https://other.example", confirm=True)
        private = json.loads((self.cc_dir / "private.json").read_text("utf-8"))
        self.assertEqual(private["ANTHROPIC_BASE_URL"], "https://other.example")

    def test_profile_delete_requires_manifest(self):
        self.init()
        self.write_profile("custom", {"model": "sonnet"})
        (self.cc_dir / "profiles.manifest.json").unlink()
        with self.assertRaises(SwitchError) as caught:
            self.app.profile_delete("custom")
        self.assertEqual(caught.exception.code, 400)
        self.assertTrue((self.profiles / "custom.json").is_file())
        self.app.sync()
        self.app.profile_delete("custom")
        self.assertFalse((self.profiles / "custom.json").exists())

    def test_available_requires_profiles_after_initialization(self):
        self.init()
        shutil.rmtree(self.profiles)
        status = self.app.status(None)
        self.assertTrue(status["initialized"])
        self.assertEqual(status["profiles"], [])
        self.assertFalse(status["available"])
        self.assertIn("未找到可用的 profile", status["reason"])

    def test_profile_edit_and_delete_reject_symlinked_profiles_directory(self):
        self.init()
        outside = self.root / "outside-profiles"
        outside.mkdir()
        write_json(outside / "evil.json", {"env": {"ANTHROPIC_MODEL": "m"}})
        shutil.rmtree(self.profiles)
        try:
            os.symlink(outside, self.profiles, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("平台不允许创建目录符号链接")
        try:
            with self.assertRaises(SwitchError) as caught:
                self.app.profile_edit("evil")
            self.assertEqual(caught.exception.code, 400)
            with self.assertRaises(SwitchError) as caught:
                self.app.profile_delete("evil")
            self.assertEqual(caught.exception.code, 400)
            self.assertTrue((outside / "evil.json").is_file())
        finally:
            self.profiles.unlink()


if __name__ == "__main__":
    unittest.main()