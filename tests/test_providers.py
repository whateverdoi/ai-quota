"""Tests for response parsing, HTTP error mapping and credential discovery."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "poller"))

import providers  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status=200):
        if isinstance(payload, (bytes, bytearray)):
            self._data = bytes(payload)
        else:
            self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, size=-1):
        if size is None or size < 0:
            return self._data
        return self._data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class RecordingOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append(
            {
                "url": request.full_url,
                "headers": {k.lower(): v for k, v in request.header_items()},
                "method": request.get_method(),
                "timeout": timeout,
            }
        )
        if self.error is not None:
            raise self.error
        return FakeResponse(self.payload)


def http_error(code, url="https://example.invalid/usage", body=b"{}"):
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(body))


def make_opencode_db(path: Path, rows) -> None:
    """Create a credential table matching OpenCode v2's schema.

    rows: iterable of (integration_id, value, active, time_updated).  ``value``
    is JSON-encoded unless it is already a string.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            """CREATE TABLE credential (
                id TEXT, integration_id TEXT, label TEXT, value TEXT,
                connector_id TEXT, method_id TEXT, active INTEGER,
                time_created INTEGER, time_updated INTEGER
            )"""
        )
        for index, (integration_id, value, active, updated) in enumerate(rows):
            text = value if isinstance(value, str) else json.dumps(value)
            connection.execute(
                "INSERT INTO credential VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
                ("cred_%d" % index, integration_id, integration_id, text, active, updated, updated),
            )
        connection.commit()
    finally:
        connection.close()


OPENCODE_PAYLOAD = {
    "usage": {
        "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-12-27T09:36:48.000Z"},
        "weekly": {"status": "ok", "percent": 4, "resetsAt": "2026-12-28T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 16, "resetsAt": "2027-01-11T10:39:54.000Z"},
    }
}

DEEPSEEK_PAYLOAD = {
    "is_available": True,
    "balance_infos": [
        {
            "currency": "CNY",
            "total_balance": "12.83",
            "granted_balance": "0.00",
            "topped_up_balance": "12.83",
        }
    ],
}


class OpencodeGoParseTests(unittest.TestCase):
    def test_parses_all_three_windows(self):
        data = providers.parse_opencode_go_payload(OPENCODE_PAYLOAD)
        self.assertEqual(data["plan"], "Go")
        windows = data["windows"]
        self.assertEqual([w["id"] for w in windows], ["rolling", "weekly", "monthly"])
        self.assertEqual([w["label"] for w in windows], ["5 小时", "每周", "每月"])
        self.assertEqual([w["used_percent"] for w in windows], [0, 4, 16])
        self.assertEqual([w["remaining_percent"] for w in windows], [100, 96, 84])
        expected_ms = int(datetime(2026, 12, 27, 9, 36, 48, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(windows[0]["resets_at"], expected_ms)
        self.assertTrue(all(w["status"] == "ok" for w in windows))

    def test_non_ok_status_counts_as_exhausted(self):
        payload = {
            "usage": {
                "rolling": {"status": "exhausted", "percent": 98, "resetsAt": "2026-12-27T09:36:48Z"},
            }
        }
        window = providers.parse_opencode_go_payload(payload)["windows"][0]
        self.assertEqual(window["status"], "exhausted")
        self.assertEqual(window["used_percent"], 100)
        self.assertEqual(window["remaining_percent"], 0)

    def test_missing_status_defaults_to_ok(self):
        payload = {"usage": {"weekly": {"percent": 12}}}
        window = providers.parse_opencode_go_payload(payload)["windows"][0]
        self.assertEqual(window["status"], "ok")
        self.assertEqual(window["remaining_percent"], 88)
        self.assertIsNone(window["resets_at"])

    def test_fractional_and_clamped_percentages(self):
        payload = {
            "usage": {
                "rolling": {"percent": 12.5},
                "weekly": {"percent": "33.33"},
                "monthly": {"percent": 150},
            }
        }
        windows = providers.parse_opencode_go_payload(payload)["windows"]
        self.assertEqual(windows[0]["used_percent"], 12.5)
        self.assertEqual(windows[0]["remaining_percent"], 87.5)
        self.assertEqual(windows[1]["used_percent"], 33.33)
        self.assertEqual(windows[1]["remaining_percent"], 66.67)
        self.assertEqual(windows[2]["used_percent"], 100)
        self.assertEqual(windows[2]["remaining_percent"], 0)

    def test_bad_windows_are_skipped(self):
        payload = {
            "usage": {
                "rolling": {"percent": "abc"},
                "weekly": {"percent": True},
                "monthly": {"percent": 20},
            }
        }
        windows = providers.parse_opencode_go_payload(payload)["windows"]
        self.assertEqual([w["id"] for w in windows], ["monthly"])

    def test_bad_payloads_raise_sanitized_error(self):
        for payload in (None, [], {}, {"usage": None}, {"usage": {"rolling": {"percent": "x"}}}):
            with self.subTest(payload=payload):
                with self.assertRaises(providers.ProviderError) as caught:
                    providers.parse_opencode_go_payload(payload)
                self.assertEqual(caught.exception.code, "bad_response")
                self.assertEqual(caught.exception.message, "响应格式异常")


class DeepseekParseTests(unittest.TestCase):
    def test_parses_balance_infos(self):
        data = providers.parse_deepseek_payload(DEEPSEEK_PAYLOAD)
        self.assertTrue(data["is_available"])
        self.assertEqual(
            data["balances"],
            [{"currency": "CNY", "total": "12.83", "granted": "0.00", "topped_up": "12.83"}],
        )

    def test_numeric_amounts_become_strings(self):
        payload = {
            "is_available": False,
            "balance_infos": [
                {"currency": "usd", "total_balance": 3.5, "granted_balance": None, "topped_up_balance": "3.50"}
            ],
        }
        data = providers.parse_deepseek_payload(payload)
        self.assertFalse(data["is_available"])
        self.assertEqual(
            data["balances"],
            [{"currency": "USD", "total": "3.5", "granted": None, "topped_up": "3.50"}],
        )

    def test_empty_balance_list_is_allowed(self):
        data = providers.parse_deepseek_payload({"is_available": True, "balance_infos": []})
        self.assertEqual(data["balances"], [])

    def test_missing_fields_are_none(self):
        data = providers.parse_deepseek_payload({"balance_infos": [{"total_balance": "1.00"}]})
        self.assertIsNone(data["is_available"])
        self.assertEqual(data["balances"][0]["currency"], "")
        self.assertIsNone(data["balances"][0]["granted"])

    def test_bad_payloads_raise(self):
        payloads = (
            None,
            {},
            {"is_available": True},
            {"balance_infos": "nope"},
            {"balance_infos": [{"currency": "CNY", "total_balance": "abc"}]},
            {"balance_infos": [{"currency": "CNY", "total_balance": "NaN"}]},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(providers.ProviderError) as caught:
                    providers.parse_deepseek_payload(payload)
                self.assertEqual(caught.exception.code, "bad_response")


class HttpErrorMappingTests(unittest.TestCase):
    def test_http_statuses_map_to_safe_errors(self):
        cases = {401: "auth", 403: "auth", 429: "rate_limit", 500: "http", 404: "http"}
        for status, code in cases.items():
            with self.subTest(status=status):
                with self.assertRaises(providers.ProviderError) as caught:
                    providers._http_get_json("https://example.invalid", {}, opener=RecordingOpener(error=http_error(status)))
                self.assertEqual(caught.exception.code, code)
                self.assertIn("HTTP %d" % status, caught.exception.message)
                self.assertNotIn("example.invalid", caught.exception.message)

    def test_network_errors_are_sanitized(self):
        errors = (
            urllib.error.URLError("boom with sk-secret-key"),
            TimeoutError("timed out sk-secret-key"),
            OSError("socket sk-secret-key"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(providers.ProviderError) as caught:
                    providers._http_get_json("https://example.invalid", {}, opener=RecordingOpener(error=error))
                self.assertEqual(caught.exception.code, "network")
                self.assertEqual(caught.exception.message, "网络连接失败或超时")
                self.assertNotIn("sk-secret", str(caught.exception))

    def test_invalid_and_oversized_bodies(self):
        with self.assertRaises(providers.ProviderError) as caught:
            providers._http_get_json("https://example.invalid", {}, opener=RecordingOpener(payload=b"<html>"))
        self.assertEqual(caught.exception.code, "bad_response")

        huge = b"{" + b" " * (providers.MAX_RESPONSE_BYTES + 10) + b"}"
        with self.assertRaises(providers.ProviderError) as caught:
            providers._http_get_json("https://example.invalid", {}, opener=RecordingOpener(payload=huge))
        self.assertEqual(caught.exception.code, "bad_response")


class FetcherTests(unittest.TestCase):
    def test_fetch_opencode_go(self):
        opener = RecordingOpener(payload=OPENCODE_PAYLOAD)
        secret = "oc_secret_value_123"
        data = providers.fetch_opencode_go(secret, opener=opener)
        self.assertEqual(len(opener.calls), 1)
        call = opener.calls[0]
        self.assertEqual(call["url"], providers.OPENCODE_GO_URL)
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["headers"]["authorization"], "Bearer " + secret)
        self.assertEqual(call["headers"]["accept"], "application/json")
        self.assertEqual(call["timeout"], providers.HTTP_TIMEOUT)
        self.assertEqual(len(data["windows"]), 3)
        self.assertNotIn(secret, json.dumps(data))

    def test_fetch_deepseek(self):
        opener = RecordingOpener(payload=DEEPSEEK_PAYLOAD)
        secret = "ds_secret_value_456"
        data = providers.fetch_deepseek(secret, opener=opener)
        call = opener.calls[0]
        self.assertEqual(call["url"], providers.DEEPSEEK_BALANCE_URL)
        self.assertEqual(call["headers"]["authorization"], "Bearer " + secret)
        self.assertEqual(data["balances"][0]["total"], "12.83")
        self.assertNotIn(secret, json.dumps(data))


class CredentialResolutionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.paths = providers.SourcePaths(
            config_file=root / "config" / "config.json",
            opencode_db=root / "opencode" / "opencode.db",
            opencode_auth=root / "opencode" / "auth.json",
            pi_auth=root / "pi" / "agent" / "auth.json",
        )
        for path in (self.paths.config_file, self.paths.opencode_db, self.paths.opencode_auth, self.paths.pi_auth):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.root = root

    def write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_nothing_configured_returns_none(self):
        self.assertIsNone(providers.resolve_opencode_go(self.paths, {}))
        self.assertIsNone(providers.resolve_deepseek(self.paths, {}))

    def test_precedence_chain(self):
        self.write_json(self.paths.pi_auth, {"opencode-go": {"type": "api_key", "key": "pi-key"}})
        self.assertEqual(providers.resolve_opencode_go(self.paths, {}).value, "pi-key")

        self.write_json(self.paths.opencode_auth, {"opencode": {"type": "api", "key": "legacy-key"}})
        credential = providers.resolve_opencode_go(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("legacy-key", "opencode-auth"))

        make_opencode_db(
            self.paths.opencode_db,
            [("opencode", {"type": "key", "key": "db-key"}, 1, 10)],
        )
        credential = providers.resolve_opencode_go(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("db-key", "opencode-db"))

        self.write_json(self.paths.config_file, {"opencode_api_key": "config-key"})
        credential = providers.resolve_opencode_go(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("config-key", "config"))

        credential = providers.resolve_opencode_go(self.paths, {"OPENCODE_API_KEY": "env-key"})
        self.assertEqual((credential.value, credential.source), ("env-key", "env"))

    def test_deepseek_precedence_chain(self):
        self.write_json(self.paths.pi_auth, {"deepseek": {"type": "api_key", "key": "pi-ds"}})
        self.assertEqual(providers.resolve_deepseek(self.paths, {}).value, "pi-ds")

        self.write_json(self.paths.opencode_auth, {"deepseek": {"type": "api", "key": "legacy-ds"}})
        credential = providers.resolve_deepseek(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("legacy-ds", "opencode-auth"))

        make_opencode_db(
            self.paths.opencode_db,
            [("deepseek", {"type": "key", "key": "db-ds"}, 1, 10)],
        )
        credential = providers.resolve_deepseek(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("db-ds", "opencode-db"))

        self.write_json(self.paths.config_file, {"deepseek_api_key": "config-ds"})
        self.assertEqual(providers.resolve_deepseek(self.paths, {}).value, "config-ds")
        self.assertEqual(
            providers.resolve_deepseek(self.paths, {"DEEPSEEK_API_KEY": "env-ds"}).value, "env-ds"
        )

    def test_db_uses_only_active_latest_key_of_expected_type(self):
        make_opencode_db(
            self.paths.opencode_db,
            [
                ("opencode", {"type": "key", "key": "inactive"}, 0, 500),
                ("opencode", {"type": "key", "key": "older-active"}, 1, 100),
                ("opencode", {"type": "key", "key": "newer-active"}, 1, 200),
                ("opencode", {"type": "oauth", "access": "not-a-static-key"}, 1, 300),
                ("opencode-go", {"type": "key", "key": "go-integration"}, 1, 50),
                ("other", {"type": "key", "key": "other-provider"}, 1, 999),
            ],
        )
        self.assertEqual(providers.read_opencode_db_key(self.paths.opencode_db, ("opencode",)), "newer-active")
        self.assertEqual(
            providers.read_opencode_db_key(self.paths.opencode_db, ("opencode", "opencode-go")),
            "newer-active",
        )
        self.assertEqual(
            providers.read_opencode_db_key(self.paths.opencode_db, ("opencode-go",)), "go-integration"
        )
        self.assertIsNone(providers.read_opencode_db_key(self.paths.opencode_db, ("missing",)))

    def test_db_is_opened_read_only(self):
        make_opencode_db(
            self.paths.opencode_db,
            [("opencode", {"type": "key", "key": "db-key"}, 1, 10)],
        )
        before = {p.name: p.read_bytes() for p in self.paths.opencode_db.parent.iterdir()}
        self.assertEqual(providers.resolve_opencode_go(self.paths, {}).value, "db-key")
        after = {p.name: p.read_bytes() for p in self.paths.opencode_db.parent.iterdir()}
        self.assertEqual(before, after)

    def test_oauth_entries_are_not_used_as_static_keys(self):
        self.write_json(self.paths.pi_auth, {"opencode-go": {"type": "oauth", "access": "a", "refresh": "r"}})
        self.write_json(self.paths.opencode_auth, {"opencode": {"type": "oauth", "access": "a"}})
        self.assertIsNone(providers.resolve_opencode_go(self.paths, {}))

    def test_malformed_files_are_ignored(self):
        self.paths.config_file.write_text("{not json", encoding="utf-8")
        self.paths.pi_auth.write_text("[]", encoding="utf-8")
        self.paths.opencode_auth.write_text(json.dumps({"opencode": "a-bare-string"}), encoding="utf-8")
        self.assertIsNone(providers.resolve_opencode_go(self.paths, {}))

    def test_broken_db_falls_back_to_pi(self):
        self.paths.opencode_db.write_bytes(b"this is not a sqlite database")
        self.write_json(self.paths.pi_auth, {"opencode-go": {"type": "api_key", "key": "pi-key"}})
        credential = providers.resolve_opencode_go(self.paths, {})
        self.assertEqual((credential.value, credential.source), ("pi-key", "pi-auth"))

    def test_blank_keys_are_ignored(self):
        self.write_json(self.paths.pi_auth, {"opencode-go": {"type": "api_key", "key": "   "}})
        self.assertIsNone(providers.resolve_opencode_go(self.paths, {}))
        self.assertIsNone(providers.resolve_opencode_go(self.paths, {"OPENCODE_API_KEY": "  ", "OPENCODE_GO_API_KEY": ""}))

    def test_opencode_go_env_alias(self):
        credential = providers.resolve_opencode_go(self.paths, {"OPENCODE_GO_API_KEY": "go-env"})
        self.assertEqual((credential.value, credential.source), ("go-env", "env"))


if __name__ == "__main__":
    unittest.main()
