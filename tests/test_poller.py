"""Tests for the collector: state merging, staleness, atomic writes, locking."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "poller"))
sys.path.insert(0, str(ROOT / "tests"))

import poller  # noqa: E402
from test_providers import DEEPSEEK_PAYLOAD, OPENCODE_PAYLOAD, FakeResponse, make_opencode_db  # noqa: E402

OPENCODE_KEY = "oc_secret_opencode_key_123456"
DEEPSEEK_KEY = "ds_secret_deepseek_key_654321"


class Router:
    """Fake urlopen: routes by URL fragment, records calls."""

    def __init__(self, handlers=None):
        self.handlers = handlers or {}
        self.urls = []

    def __call__(self, request, timeout=None):
        self.urls.append(request.full_url)
        for fragment, handler in self.handlers.items():
            if fragment in request.full_url:
                if isinstance(handler, BaseException):
                    raise handler
                if isinstance(handler, bytes):
                    return FakeResponse(handler)
                return FakeResponse(handler)
        if "opencode.ai" in request.full_url:
            return FakeResponse(OPENCODE_PAYLOAD)
        if "deepseek.com" in request.full_url:
            return FakeResponse(DEEPSEEK_PAYLOAD)
        raise AssertionError("unexpected URL: " + request.full_url)


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "err", {}, io.BytesIO(b"{}"))


def file_mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class PollerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.env = {
            "HOME": str(self.root / "home"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
        }
        self.paths = poller.build_paths(self.env)

    def install_fake_logins(self, opencode_key=OPENCODE_KEY, deepseek_key=DEEPSEEK_KEY):
        make_opencode_db(
            self.paths.sources.opencode_db,
            [
                ("opencode", {"type": "key", "key": opencode_key}, 1, 20),
                ("deepseek", {"type": "key", "key": deepseek_key}, 1, 10),
            ],
        )


class PollOnceTests(PollerTestBase):
    def test_success_writes_token_free_snapshot(self):
        self.install_fake_logins()
        opener = Router()
        state = poller.poll_once(self.paths, opener=opener, env={}, now=1_000_000.0)

        self.assertEqual(state["schema"], 1)
        self.assertEqual(state["updated_at"], 1_000_000_000)
        self.assertNotIn("demo", state)
        self.assertEqual(set(state["providers"]), {"opencode_go", "deepseek"})
        self.assertEqual(len(opener.urls), 2)

        opencode = state["providers"]["opencode_go"]
        self.assertEqual(opencode["status"], "ok")
        self.assertIsNone(opencode["error"])
        self.assertIsNone(opencode["error_code"])
        self.assertEqual(opencode["credential_source"], "opencode-db")
        self.assertEqual(opencode["plan"], "Go")
        self.assertEqual(opencode["last_success_at"], 1_000_000_000)
        self.assertEqual(opencode["fetched_at"], 1_000_000_000)
        self.assertEqual([w["remaining_percent"] for w in opencode["windows"]], [100, 96, 84])
        self.assertEqual([w["used_percent"] for w in opencode["windows"]], [0, 4, 16])

        deepseek = state["providers"]["deepseek"]
        self.assertEqual(deepseek["status"], "ok")
        self.assertTrue(deepseek["is_available"])
        self.assertEqual(deepseek["balances"][0]["total"], "12.83")
        self.assertEqual(deepseek["credential_source"], "opencode-db")

        # On-disk snapshot matches and contains no credentials.
        text = self.paths.state_file.read_text(encoding="utf-8")
        self.assertEqual(json.loads(text), state)
        for secret in (OPENCODE_KEY, DEEPSEEK_KEY, "Bearer", "Authorization", "oc_secret", "ds_secret"):
            self.assertNotIn(secret, text)
        self.assertEqual(file_mode(self.paths.state_file), 0o600)
        self.assertEqual(file_mode(self.paths.cache_dir), 0o700)
        self.assertEqual(sorted(p.name for p in self.paths.cache_dir.iterdir()), ["state.json"])

    def test_failure_keeps_last_good_data_marked_stale(self):
        self.install_fake_logins()
        first = poller.poll_once(self.paths, opener=Router(), env={}, now=1000.0)
        second = poller.poll_once(
            self.paths,
            opener=Router({"opencode.ai": urllib.error.URLError("boom " + OPENCODE_KEY)}),
            env={},
            now=2000.0,
        )

        opencode = second["providers"]["opencode_go"]
        self.assertEqual(opencode["status"], "stale")
        self.assertEqual(opencode["error_code"], "network")
        self.assertEqual(opencode["error"], "网络连接失败或超时")
        self.assertEqual(opencode["last_success_at"], 1_000_000)
        self.assertEqual(opencode["fetched_at"], 2_000_000)
        self.assertEqual(opencode["windows"], first["providers"]["opencode_go"]["windows"])
        self.assertEqual(opencode["credential_source"], "opencode-db")

        # The other provider still refreshed normally.
        deepseek = second["providers"]["deepseek"]
        self.assertEqual(deepseek["status"], "ok")
        self.assertEqual(deepseek["last_success_at"], 2_000_000)

        # A second failure keeps the original good timestamp and data.
        third = poller.poll_once(
            self.paths,
            opener=Router({"opencode.ai": http_error(503)}),
            env={},
            now=3000.0,
        )
        again = third["providers"]["opencode_go"]
        self.assertEqual(again["status"], "stale")
        self.assertEqual(again["error_code"], "http")
        self.assertEqual(again["error"], "服务返回错误（HTTP 503）")
        self.assertEqual(again["last_success_at"], 1_000_000)
        self.assertEqual(again["windows"], first["providers"]["opencode_go"]["windows"])

        text = self.paths.state_file.read_text(encoding="utf-8")
        for secret in (OPENCODE_KEY, DEEPSEEK_KEY, "boom", "Authorization"):
            self.assertNotIn(secret, text)

    def test_failure_without_previous_data_never_shows_zero(self):
        # No credential store at all: no network call should happen.
        opener = Router()
        state = poller.poll_once(self.paths, opener=opener, env={}, now=1000.0)
        self.assertEqual(opener.urls, [])

        for provider_id, fields in (("opencode_go", ("windows",)), ("deepseek", ("balances",))):
            entry = state["providers"][provider_id]
            self.assertEqual(entry["status"], "error")
            self.assertEqual(entry["error"], "未找到登录凭据")
            self.assertEqual(entry["error_code"], "no_auth")
            self.assertIsNone(entry["last_success_at"])
            self.assertIsNone(entry["credential_source"])
            for field in fields:
                self.assertEqual(entry[field], [])

        # Still error on the next run (no stale promotion).
        again = poller.poll_once(self.paths, opener=Router(), env={}, now=2000.0)
        self.assertEqual(again["providers"]["opencode_go"]["status"], "error")

    def test_http_auth_and_rate_limit_errors(self):
        self.install_fake_logins()
        state = poller.poll_once(
            self.paths,
            opener=Router({"opencode.ai": http_error(401), "deepseek.com": http_error(429)}),
            env={},
            now=1000.0,
        )
        opencode = state["providers"]["opencode_go"]
        deepseek = state["providers"]["deepseek"]
        self.assertEqual((opencode["status"], opencode["error_code"]), ("error", "auth"))
        self.assertEqual(opencode["error"], "登录已失效（HTTP 401）")
        self.assertEqual((deepseek["status"], deepseek["error_code"]), ("error", "rate_limit"))
        self.assertEqual(deepseek["error"], "请求过于频繁（HTTP 429）")

    def test_bad_responses_are_reported_per_provider(self):
        self.install_fake_logins()
        state = poller.poll_once(
            self.paths,
            opener=Router({"opencode.ai": {"usage": {}}, "deepseek.com": b"<html>oops</html>"}),
            env={},
            now=1000.0,
        )
        for provider_id in ("opencode_go", "deepseek"):
            entry = state["providers"][provider_id]
            self.assertEqual(entry["status"], "error")
            self.assertEqual(entry["error_code"], "bad_response")
            self.assertEqual(entry["error"], "响应格式异常")
        text = self.paths.state_file.read_text(encoding="utf-8")
        self.assertNotIn("oops", text)

    def test_one_provider_ok_other_missing_login(self):
        # Only an OpenCode Go credential exists; DeepSeek has no login.
        make_opencode_db(
            self.paths.sources.opencode_db,
            [("opencode", {"type": "key", "key": OPENCODE_KEY}, 1, 20)],
        )
        state = poller.poll_once(self.paths, opener=Router(), env={}, now=1000.0)
        self.assertEqual(state["providers"]["opencode_go"]["status"], "ok")
        self.assertEqual(state["providers"]["deepseek"]["status"], "error")
        self.assertEqual(state["providers"]["deepseek"]["error_code"], "no_auth")

    def test_env_credential_is_used_and_source_recorded(self):
        opener = Router()
        state = poller.poll_once(
            self.paths,
            opener=opener,
            env={"OPENCODE_API_KEY": OPENCODE_KEY, "DEEPSEEK_API_KEY": DEEPSEEK_KEY},
            now=1000.0,
        )
        self.assertEqual(state["providers"]["opencode_go"]["status"], "ok")
        self.assertEqual(state["providers"]["opencode_go"]["credential_source"], "env")
        self.assertEqual(state["providers"]["deepseek"]["credential_source"], "env")
        self.assertNotIn(OPENCODE_KEY, self.paths.state_file.read_text(encoding="utf-8"))

    def test_corrupt_previous_state_is_ignored(self):
        self.install_fake_logins()
        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        for garbage in ("{not json", "[]", '{"providers": "nope"}', ""):
            self.paths.state_file.write_text(garbage, encoding="utf-8")
            state = poller.poll_once(self.paths, opener=Router(), env={}, now=1000.0)
            self.assertEqual(state["providers"]["opencode_go"]["status"], "ok")
            self.assertIsNone(poller.load_state(self.paths)["providers"]["opencode_go"]["error"])

    def test_previous_stale_state_without_success_is_not_reused(self):
        self.install_fake_logins()
        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        self.paths.state_file.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "updated_at": 1,
                    "providers": {
                        "opencode_go": {
                            "id": "opencode_go",
                            "status": "error",
                            "last_success_at": None,
                            "windows": [],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        state = poller.poll_once(
            self.paths, opener=Router({"opencode.ai": http_error(500)}), env={}, now=1000.0
        )
        self.assertEqual(state["providers"]["opencode_go"]["status"], "error")
        self.assertEqual(state["providers"]["opencode_go"]["error_code"], "http")

    def test_unexpected_exception_does_not_leak_details(self):
        self.install_fake_logins()

        def explode(request, timeout=None):
            raise RuntimeError("secret " + OPENCODE_KEY)

        state = poller.poll_once(self.paths, opener=explode, env={}, now=1000.0)
        opencode = state["providers"]["opencode_go"]
        self.assertEqual(opencode["status"], "error")
        self.assertEqual(opencode["error_code"], "internal")
        self.assertEqual(opencode["error"], "内部错误")
        self.assertNotIn(OPENCODE_KEY, self.paths.state_file.read_text(encoding="utf-8"))


class LockAndCliTests(PollerTestBase):
    def run_main(self, argv, extra_env=None):
        env = dict(self.env)
        env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        if extra_env:
            env.update(extra_env)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = poller.main(argv)
        return code, out.getvalue()

    def test_lock_is_exclusive(self):
        with poller.acquire_lock(self.paths) as first:
            self.assertTrue(first)
            self.assertEqual(file_mode(self.paths.lock_file), 0o600)
            with poller.acquire_lock(self.paths) as second:
                self.assertFalse(second)
        with poller.acquire_lock(self.paths) as third:
            self.assertTrue(third)

    def test_run_skips_when_locked(self):
        with poller.acquire_lock(self.paths) as locked:
            self.assertTrue(locked)
            code, output = self.run_main(["run"])
        self.assertEqual(code, 0)
        self.assertIn("另一个采集进程正在运行", output)
        self.assertFalse(self.paths.state_file.exists())

    def test_cli_run_status_demo(self):
        # status before anything exists
        code, output = self.run_main(["status"])
        self.assertEqual(code, 1)
        self.assertIn("还没有数据", output)

        # run with no credentials at all: no network, writes error snapshot.
        code, output = self.run_main(["run"])
        self.assertEqual(code, 0)
        self.assertIn("未找到登录凭据", output)
        self.assertTrue(self.paths.state_file.exists())

        state = poller.load_state(self.paths)
        self.assertEqual(state["providers"]["opencode_go"]["status"], "error")
        self.assertEqual(state["providers"]["deepseek"]["status"], "error")

        code, output = self.run_main(["status"])
        self.assertEqual(code, 0)
        self.assertIn("【无数据】", output)

        code, output = self.run_main(["demo"])
        self.assertEqual(code, 0)
        self.assertIn("已写入演示数据", output)
        state = poller.load_state(self.paths)
        self.assertTrue(state["demo"])
        self.assertEqual(state["providers"]["opencode_go"]["status"], "ok")
        self.assertIn("演示数据", output)

        code, output = self.run_main(["status"])
        self.assertEqual(code, 0)
        self.assertIn("剩余 88%", output)
        self.assertIn("¥12.83", output)

    def test_unknown_command_is_rejected(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main(["nonsense"])
        self.assertNotEqual(caught.exception.code, 0)


class FormattingTests(unittest.TestCase):
    def test_countdown_formatting(self):
        now = 1_000_000_000.0
        hour = 3600 * 1000
        self.assertEqual(poller._fmt_countdown(None, now), "重置时间未知")
        self.assertEqual(poller._fmt_countdown(now - 1, now), "已重置，待刷新")
        self.assertEqual(poller._fmt_countdown(now + 5_000, now), "1 分钟后重置")
        self.assertEqual(poller._fmt_countdown(now + 2 * hour + 41 * 60_000, now), "2 小时 41 分钟后重置")
        self.assertEqual(poller._fmt_countdown(now + 3 * hour, now), "3 小时后重置")
        self.assertEqual(poller._fmt_countdown(now + 24 * hour + 9 * hour, now), "1 天 9 小时后重置")
        self.assertEqual(poller._fmt_countdown(now + 48 * hour, now), "2 天后重置")

    def test_money_and_remaining_formatting(self):
        self.assertEqual(poller._money_text("CNY", "12.83"), "¥12.83")
        self.assertEqual(poller._money_text("USD", "3.50"), "$3.50")
        self.assertEqual(poller._money_text("HKD", "10.00"), "HKD 10.00")
        self.assertEqual(poller._money_text("", "10.00"), "10.00")
        self.assertEqual(poller._fmt_remaining(100), "100%")
        self.assertEqual(poller._fmt_remaining(87.5), "87.5%")
        self.assertEqual(poller._fmt_remaining(None), "?")

    def test_format_state_never_contains_secrets(self):
        state = poller.build_demo_state(now=1_700_000_000.0)
        text = poller.format_state(state, now=1_700_000_000.0)
        self.assertIn("演示数据", text)
        self.assertIn("OpenCode Go", text)
        self.assertIn("剩余 88%", text)
        self.assertIn("DeepSeek", text)
        self.assertIn("余额 ¥12.83", text)
        self.assertIn("充值 ¥12.83 / 赠金 ¥0.00", text)

        state["providers"]["opencode_go"]["error"] = None
        self.assertIn("5 小时", text)
        self.assertIn("每周", text)
        self.assertIn("每月", text)

    def test_demo_state_is_well_formed(self):
        now = 1_700_000_000.0
        state = poller.build_demo_state(now=now)
        self.assertTrue(state["demo"])
        self.assertEqual(set(state["providers"]), {"opencode_go", "deepseek"})
        for window in state["providers"]["opencode_go"]["windows"]:
            self.assertGreater(window["resets_at"], now * 1000)
            self.assertEqual(window["used_percent"] + window["remaining_percent"], 100)
        self.assertEqual(state["providers"]["deepseek"]["balances"][0]["currency"], "CNY")


class FixtureTests(unittest.TestCase):
    def test_fixture_matches_demo_shape(self):
        fixture_path = ROOT / "fixtures" / "state-demo.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        demo = poller.build_demo_state(now=1_700_000_000.0)

        self.assertTrue(fixture["demo"])
        self.assertEqual(fixture["schema"], demo["schema"])
        self.assertEqual(list(fixture["providers"]), list(demo["providers"]))
        self.assertEqual(
            [w["id"] for w in fixture["providers"]["opencode_go"]["windows"]],
            [w["id"] for w in demo["providers"]["opencode_go"]["windows"]],
        )
        self.assertEqual(
            set(fixture["providers"]["opencode_go"]),
            set(demo["providers"]["opencode_go"]),
        )
        self.assertEqual(
            set(fixture["providers"]["deepseek"]),
            set(demo["providers"]["deepseek"]),
        )
        self.assertEqual(
            set(fixture["providers"]["deepseek"]["balances"][0]),
            set(demo["providers"]["deepseek"]["balances"][0]),
        )


if __name__ == "__main__":
    unittest.main()
