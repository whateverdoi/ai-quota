"""Provider adapters and credential discovery for ai-quota.

Only the Python standard library is used.

Design rules
------------
* Credential stores are opened **read-only**; nothing here refreshes or writes
  a login.
* Raw keys never appear in return values other than ``Credential.value`` and
  are never included in error messages.  Errors are short Chinese sentences
  that are safe to store in the public state file and show in the UI.
* Response parsing is separated from network I/O so it can be unit-tested
  with fixtures.
"""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

USER_AGENT = "ai-quota/0.1.0"
HTTP_TIMEOUT = 15.0
MAX_RESPONSE_BYTES = 256 * 1024

OPENCODE_GO_URL = "https://opencode.ai/zen/go/v1/usage"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"

# The window names are the API's own keys, in the order the console lists them.
OPENCODE_GO_WINDOWS = (
    ("rolling", "5 小时"),
    ("weekly", "每周"),
    ("monthly", "每月"),
)

# Errors ---------------------------------------------------------------


class ProviderError(Exception):
    """A failure that is safe to persist and display.

    ``code`` is a stable machine-readable category; ``message`` is a short
    Chinese description.  Neither contains credentials, paths or raw bodies.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Credentials ----------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    value: str
    source: str  # env | config | opencode-db | opencode-auth | pi-auth


@dataclass(frozen=True)
class SourcePaths:
    """Locations of the optional config file and the existing CLI logins."""

    config_file: Path
    opencode_db: Path
    opencode_auth: Path
    pi_auth: Path


def _clean_key(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _env_key(env: Mapping[str, str], names: Iterable[str]) -> str | None:
    for name in names:
        key = _clean_key(env.get(name))
        if key:
            return key
    return None


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _config_key(config_file: Path, field: str) -> str | None:
    data = _read_json_dict(config_file)
    if not data:
        return None
    return _clean_key(data.get(field))


def read_opencode_db_key(db_path: Path, integration_ids: Iterable[str]) -> str | None:
    """Read a static API key from OpenCode's credential table (read-only).

    OpenCode (v2.x) keeps credentials in ``~/.local/share/opencode/opencode.db``
    in the ``credential`` table: ``integration_id`` identifies the provider and
    ``value`` is JSON such as ``{"type": "key", "key": "..."}``.  The database is
    opened read-only so a running OpenCode keeps full ownership of it.
    """
    ids = tuple(integration_ids)
    if not ids or not db_path.is_file():
        return None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = connection.execute(
            "SELECT value FROM credential "
            "WHERE active = 1 AND integration_id IN (%s) "
            "ORDER BY time_updated DESC" % placeholders,
            ids,
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()

    for (raw_value,) in rows:
        if not isinstance(raw_value, str):
            continue
        try:
            record = json.loads(raw_value)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") not in (None, "key", "api", "api_key"):
            continue
        key = _clean_key(record.get("key"))
        if key:
            return key
    return None


def read_auth_json_key(auth_path: Path, provider_ids: Iterable[str]) -> str | None:
    """Read a static API key from an OpenCode/pi ``auth.json`` style file.

    Both formats are a JSON object keyed by provider id.  Entries look like
    ``{"type": "api", "key": "..."}`` (OpenCode) or
    ``{"type": "api_key", "key": "..."}`` (pi).  OAuth entries have no ``key``
    and are ignored: this tool never touches tokens it would have to refresh.
    """
    data = _read_json_dict(auth_path)
    if not data:
        return None
    for provider_id in provider_ids:
        entry = data.get(provider_id)
        if not isinstance(entry, dict):
            continue
        if entry.get("type") not in (None, "api", "api_key", "key"):
            continue
        key = _clean_key(entry.get("key"))
        if key:
            return key
    return None


def resolve_opencode_go(
    paths: SourcePaths, env: Mapping[str, str] | None = None
) -> Credential | None:
    """Find the OpenCode Go (or OpenCode) API key.

    Order: environment -> config file -> OpenCode credential DB -> legacy
    OpenCode ``auth.json`` -> pi ``auth.json``.
    """
    env = os.environ if env is None else env
    key = _env_key(env, ("OPENCODE_API_KEY", "OPENCODE_GO_API_KEY"))
    if key:
        return Credential(key, "env")
    key = _config_key(paths.config_file, "opencode_api_key")
    if key:
        return Credential(key, "config")
    key = read_opencode_db_key(paths.opencode_db, ("opencode", "opencode-go"))
    if key:
        return Credential(key, "opencode-db")
    key = read_auth_json_key(paths.opencode_auth, ("opencode", "opencode-go"))
    if key:
        return Credential(key, "opencode-auth")
    key = read_auth_json_key(paths.pi_auth, ("opencode-go", "opencode"))
    if key:
        return Credential(key, "pi-auth")
    return None


def resolve_deepseek(
    paths: SourcePaths, env: Mapping[str, str] | None = None
) -> Credential | None:
    """Find the DeepSeek API key using the same source order."""
    env = os.environ if env is None else env
    key = _env_key(env, ("DEEPSEEK_API_KEY",))
    if key:
        return Credential(key, "env")
    key = _config_key(paths.config_file, "deepseek_api_key")
    if key:
        return Credential(key, "config")
    key = read_opencode_db_key(paths.opencode_db, ("deepseek",))
    if key:
        return Credential(key, "opencode-db")
    key = read_auth_json_key(paths.opencode_auth, ("deepseek",))
    if key:
        return Credential(key, "opencode-auth")
    key = read_auth_json_key(paths.pi_auth, ("deepseek",))
    if key:
        return Credential(key, "pi-auth")
    return None


# HTTP ------------------------------------------------------------------


def _http_get_json(
    url: str,
    headers: Mapping[str, str],
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = HTTP_TIMEOUT,
) -> Any:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        if code in (401, 403):
            raise ProviderError("auth", "登录已失效（HTTP %d）" % code) from None
        if code == 429:
            raise ProviderError("rate_limit", "请求过于频繁（HTTP 429）") from None
        raise ProviderError("http", "服务返回错误（HTTP %d）" % code) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        raise ProviderError("network", "网络连接失败或超时") from None

    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError("bad_response", "响应格式异常")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProviderError("bad_response", "响应格式异常") from None


# Response parsing ------------------------------------------------------


def _clean_percent(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value.strip()) if isinstance(value, str) else float(value)
    except (ValueError, AttributeError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    number = min(100.0, max(0.0, number))
    if number.is_integer():
        return int(number)
    return round(number, 2)


def _remaining_from_used(used: int | float) -> int | float:
    rest = round(100.0 - float(used), 2)
    if rest.is_integer():
        return int(rest)
    return rest


def _epoch_ms_from_iso(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _clean_money(value: Any) -> str | None:
    """Validate a money field and return it as a plain decimal string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if not amount.is_finite():
        return None
    return format(amount, "f")


def parse_opencode_go_payload(payload: Any) -> dict[str, Any]:
    """Turn OpenCode Go's ``/zen/go/v1/usage`` document into state fields."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        raise ProviderError("bad_response", "响应格式异常")
    windows = []
    for window_id, label in OPENCODE_GO_WINDOWS:
        raw = usage.get(window_id)
        if not isinstance(raw, dict):
            continue
        percent = _clean_percent(raw.get("percent"))
        if percent is None:
            continue
        status = raw.get("status")
        status = status.strip() if isinstance(status, str) and status.strip() else "ok"
        if status.lower() == "ok":
            used: int | float = percent
        else:
            # The API keeps reporting a percentage a point or two short of
            # spent even after a window is capped; a non-ok status wins.
            used = 100
        windows.append(
            {
                "id": window_id,
                "label": label,
                "used_percent": used,
                "remaining_percent": _remaining_from_used(used),
                "status": status,
                "resets_at": _epoch_ms_from_iso(raw.get("resetsAt")),
            }
        )
    if not windows:
        raise ProviderError("bad_response", "响应格式异常")
    return {"plan": "Go", "windows": windows}


def parse_deepseek_payload(payload: Any) -> dict[str, Any]:
    """Turn DeepSeek's ``/user/balance`` document into state fields."""
    if not isinstance(payload, dict):
        raise ProviderError("bad_response", "响应格式异常")
    infos = payload.get("balance_infos")
    if not isinstance(infos, list):
        raise ProviderError("bad_response", "响应格式异常")
    balances = []
    for item in infos:
        if not isinstance(item, dict):
            continue
        total = _clean_money(item.get("total_balance"))
        if total is None:
            continue
        currency = item.get("currency")
        currency = currency.strip().upper() if isinstance(currency, str) else ""
        balances.append(
            {
                "currency": currency,
                "total": total,
                "granted": _clean_money(item.get("granted_balance")),
                "topped_up": _clean_money(item.get("topped_up_balance")),
            }
        )
    if infos and not balances:
        raise ProviderError("bad_response", "响应格式异常")
    available = payload.get("is_available")
    return {
        "is_available": available if isinstance(available, bool) else None,
        "balances": balances,
    }


# Fetchers --------------------------------------------------------------


def fetch_opencode_go(
    key: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any]:
    headers = {
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    payload = _http_get_json(OPENCODE_GO_URL, headers, opener=opener, timeout=timeout)
    return parse_opencode_go_payload(payload)


def fetch_deepseek(
    key: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any]:
    headers = {
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    payload = _http_get_json(DEEPSEEK_BALANCE_URL, headers, opener=opener, timeout=timeout)
    return parse_deepseek_payload(payload)
