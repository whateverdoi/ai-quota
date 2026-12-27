#!/usr/bin/env python3
"""ai-quota collector.

Reads the logins that OpenCode and pi already keep on disk, asks the two
usage endpoints how much is left, and atomically writes a small token-free
snapshot to ``~/.cache/ai-quota/state.json``.  The Cinnamon desklet only ever
reads that snapshot.

Usage:
    poller.py [run]      collect once and write the state file (default)
    poller.py status     print the current state
    poller.py demo       write demo data so the desklet can be previewed
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

# Running `python3 poller.py` puts this directory on sys.path already; add it
# explicitly as well so importing poller as a module (tests) works the same.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import providers  # noqa: E402
from providers import ProviderError, SourcePaths  # noqa: E402

VERSION = "0.1.0"
SCHEMA_VERSION = 1

STATE_FILE = "state.json"
LOCK_FILE = "poller.lock"

SOURCE_LABELS = {
    "env": "环境变量",
    "config": "配置文件",
    "opencode-db": "OpenCode 登录",
    "opencode-auth": "OpenCode 登录",
    "pi-auth": "pi 登录",
    "demo": "演示数据",
}


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    resolver: Callable[..., providers.Credential | None]
    fetcher: Callable[..., dict[str, Any]]
    data_fields: tuple[str, ...]


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        "opencode_go",
        "OpenCode Go",
        providers.resolve_opencode_go,
        providers.fetch_opencode_go,
        ("plan", "windows"),
    ),
    ProviderSpec(
        "deepseek",
        "DeepSeek",
        providers.resolve_deepseek,
        providers.fetch_deepseek,
        ("is_available", "balances"),
    ),
)


# Paths -----------------------------------------------------------------


@dataclass(frozen=True)
class Paths:
    cache_dir: Path
    config_dir: Path
    sources: SourcePaths

    @property
    def state_file(self) -> Path:
        return self.cache_dir / STATE_FILE

    @property
    def lock_file(self) -> Path:
        return self.cache_dir / LOCK_FILE


def build_paths(env: Mapping[str, str] | None = None) -> Paths:
    """Resolve all paths from the environment (XDG layout by default)."""
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or Path.home())
    cache_home = Path(env.get("XDG_CACHE_HOME") or (home / ".cache"))
    config_home = Path(env.get("XDG_CONFIG_HOME") or (home / ".config"))
    data_home = Path(env.get("XDG_DATA_HOME") or (home / ".local" / "share"))

    cache_dir = Path(env.get("AI_QUOTA_CACHE_DIR") or (cache_home / "ai-quota"))
    config_dir = Path(env.get("AI_QUOTA_CONFIG_DIR") or (config_home / "ai-quota"))
    opencode_home = data_home / "opencode"
    sources = SourcePaths(
        config_file=config_dir / "config.json",
        opencode_db=Path(env.get("AI_QUOTA_OPENCODE_DB") or (opencode_home / "opencode.db")),
        opencode_auth=Path(env.get("AI_QUOTA_OPENCODE_AUTH") or (opencode_home / "auth.json")),
        pi_auth=Path(env.get("AI_QUOTA_PI_AUTH") or (home / ".pi" / "agent" / "auth.json")),
    )
    return Paths(cache_dir=cache_dir, config_dir=config_dir, sources=sources)


# State file ------------------------------------------------------------


def load_state(paths: Paths) -> dict[str, Any] | None:
    """Return the last state snapshot, or None when missing/unusable."""
    try:
        with open(paths.state_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        return None
    return data


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass


def save_state(state: dict[str, Any], paths: Paths) -> None:
    """Atomically write the snapshot with 0600 permissions inside a 0700 dir."""
    _ensure_private_dir(paths.cache_dir)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(paths.cache_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, paths.state_file)
        try:
            os.chmod(paths.state_file, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def acquire_lock(paths: Paths) -> Iterator[bool]:
    """Non-blocking exclusive lock so two collectors never overlap."""
    _ensure_private_dir(paths.cache_dir)
    fd = os.open(str(paths.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            try:
                os.ftruncate(fd, 0)
                os.write(fd, ("%d\n" % os.getpid()).encode("ascii"))
            except OSError:
                pass
            yield True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


# Collection ------------------------------------------------------------


def _now_ms(now: float | None = None) -> int:
    return int((time.time() if now is None else now) * 1000)


def _previous_provider(previous: dict[str, Any] | None, provider_id: str) -> dict[str, Any] | None:
    if not isinstance(previous, dict):
        return None
    providers_map = previous.get("providers")
    if not isinstance(providers_map, dict):
        return None
    entry = providers_map.get(provider_id)
    return entry if isinstance(entry, dict) else None


def _has_good_data(prev: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(prev, dict)
        and isinstance(prev.get("last_success_at"), (int, float))
        and prev.get("status") in ("ok", "stale")
    )


def _failure_entry(
    spec: ProviderSpec,
    prev: dict[str, Any] | None,
    error: ProviderError,
    now_ms: int,
) -> dict[str, Any]:
    """Keep the last good numbers (marked stale) instead of showing zeros."""
    if _has_good_data(prev):
        assert prev is not None
        entry: dict[str, Any] = {
            "id": spec.id,
            "label": spec.label,
            "status": "stale",
            "fetched_at": now_ms,
            "last_success_at": prev.get("last_success_at"),
            "error": error.message,
            "error_code": error.code,
            "credential_source": prev.get("credential_source"),
        }
        for field in spec.data_fields:
            if field in prev:
                entry[field] = prev[field]
        return entry

    entry = {
        "id": spec.id,
        "label": spec.label,
        "status": "error",
        "fetched_at": now_ms,
        "last_success_at": None,
        "error": error.message,
        "error_code": error.code,
        "credential_source": None,
    }
    for field in spec.data_fields:
        entry[field] = [] if field in ("windows", "balances") else None
    return entry


def poll_once(
    paths: Paths,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Run one collection pass, merge with the previous snapshot, save it."""
    now_ms = _now_ms(now)
    previous = load_state(paths)
    providers_out: dict[str, Any] = {}

    for spec in PROVIDER_SPECS:
        prev = _previous_provider(previous, spec.id)
        try:
            credential = spec.resolver(paths.sources, env)
            if credential is None:
                raise ProviderError("no_auth", "未找到登录凭据")
            data = spec.fetcher(credential.value, opener=opener)
            entry: dict[str, Any] = {
                "id": spec.id,
                "label": spec.label,
                "status": "ok",
                "fetched_at": now_ms,
                "last_success_at": now_ms,
                "error": None,
                "error_code": None,
                "credential_source": credential.source,
            }
            for field in spec.data_fields:
                entry[field] = data.get(field)
        except ProviderError as exc:
            entry = _failure_entry(spec, prev, exc, now_ms)
        except Exception:
            # Never let raw exception text (which may contain paths or
            # response fragments) reach the state file or the UI.
            entry = _failure_entry(spec, prev, ProviderError("internal", "内部错误"), now_ms)
        providers_out[spec.id] = entry

    state: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "updated_at": now_ms,
        "providers": providers_out,
    }
    save_state(state, paths)
    return state


# Demo data -------------------------------------------------------------


def build_demo_state(now: float | None = None) -> dict[str, Any]:
    """Build a snapshot with realistic numbers and fresh countdowns."""
    now_ms = _now_ms(now)
    return {
        "schema": SCHEMA_VERSION,
        "updated_at": now_ms,
        "demo": True,
        "providers": {
            "opencode_go": {
                "id": "opencode_go",
                "label": "OpenCode Go",
                "status": "ok",
                "fetched_at": now_ms,
                "last_success_at": now_ms,
                "error": None,
                "error_code": None,
                "credential_source": "demo",
                "plan": "Go",
                "windows": [
                    {
                        "id": "rolling",
                        "label": "5 小时",
                        "used_percent": 12,
                        "remaining_percent": 88,
                        "status": "ok",
                        "resets_at": now_ms + (2 * 3600 + 41 * 60) * 1000,
                    },
                    {
                        "id": "weekly",
                        "label": "每周",
                        "used_percent": 34,
                        "remaining_percent": 66,
                        "status": "ok",
                        "resets_at": now_ms + (1 * 86400 + 9 * 3600) * 1000,
                    },
                    {
                        "id": "monthly",
                        "label": "每月",
                        "used_percent": 58,
                        "remaining_percent": 42,
                        "status": "ok",
                        "resets_at": now_ms + (18 * 86400 + 3 * 3600) * 1000,
                    },
                ],
            },
            "deepseek": {
                "id": "deepseek",
                "label": "DeepSeek",
                "status": "ok",
                "fetched_at": now_ms,
                "last_success_at": now_ms,
                "error": None,
                "error_code": None,
                "credential_source": "demo",
                "is_available": True,
                "balances": [
                    {
                        "currency": "CNY",
                        "total": "12.83",
                        "granted": "0.00",
                        "topped_up": "12.83",
                    }
                ],
            },
        },
    }


# Human-readable output ------------------------------------------------


def _fmt_clock(ms: float | None) -> str:
    if not isinstance(ms, (int, float)):
        return "?"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000.0))


def _fmt_remaining(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    number = round(float(value), 1)
    if number.is_integer():
        return "%d%%" % int(number)
    return "%.1f%%" % number


def _fmt_countdown(target_ms: Any, now_ms: float) -> str:
    if not isinstance(target_ms, (int, float)):
        return "重置时间未知"
    delta = target_ms - now_ms
    if delta <= 0:
        return "已重置，待刷新"
    total_min = int(math.ceil(delta / 60000.0))
    days, rem = divmod(total_min, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return "%d 天 %d 小时后重置" % (days, hours) if hours else "%d 天后重置" % days
    if hours:
        return "%d 小时 %d 分钟后重置" % (hours, mins) if mins else "%d 小时后重置" % hours
    return "%d 分钟后重置" % max(1, mins)


def _money_text(currency: Any, amount: Any) -> str:
    if not isinstance(amount, str) or not amount:
        return "?"
    code = currency if isinstance(currency, str) else ""
    symbols = {"CNY": "¥", "USD": "$", "JPY": "¥", "EUR": "€", "GBP": "£"}
    symbol = symbols.get(code)
    return (symbol + amount) if symbol else ((code + " " + amount) if code else amount)


def format_state(state: dict[str, Any] | None, now: float | None = None) -> str:
    """Render the snapshot as a short terminal table (no secrets)."""
    if not state:
        return "还没有数据。请先运行：poller.py run"

    now_ms = _now_ms(now)
    lines: list[str] = []
    suffix = "（演示数据）" if state.get("demo") is True else ""
    lines.append("更新时间：%s%s" % (_fmt_clock(state.get("updated_at")), suffix))
    providers_map = state.get("providers") if isinstance(state.get("providers"), dict) else {}

    for spec in PROVIDER_SPECS:
        entry = providers_map.get(spec.id)
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status == "ok":
            tag = ""
        elif status == "stale":
            tag = "【过期】"
        else:
            tag = "【无数据】"
        source = SOURCE_LABELS.get(entry.get("credential_source") or "", "")

        head = "%s%s" % (spec.label, tag)
        if source and status != "error":
            head += "（来源：%s）" % source
        if entry.get("error"):
            head += " — %s" % entry["error"]
        lines.append(head)

        if spec.id == "opencode_go":
            windows = entry.get("windows") if isinstance(entry.get("windows"), list) else []
            for window in windows:
                if not isinstance(window, dict):
                    continue
                label = window.get("label") or window.get("id") or "?"
                if str(window.get("status", "ok")).lower() != "ok":
                    value = "已用尽"
                else:
                    value = "剩余 %s" % _fmt_remaining(window.get("remaining_percent"))
                lines.append(
                    "  %-6s %s · %s"
                    % (label, value, _fmt_countdown(window.get("resets_at"), now_ms))
                )
        elif spec.id == "deepseek":
            balances = entry.get("balances") if isinstance(entry.get("balances"), list) else []
            for balance in balances:
                if not isinstance(balance, dict):
                    continue
                detail_parts = []
                if balance.get("topped_up") is not None:
                    detail_parts.append("充值 " + _money_text(balance.get("currency"), balance.get("topped_up")))
                if balance.get("granted") is not None:
                    detail_parts.append("赠金 " + _money_text(balance.get("currency"), balance.get("granted")))
                line = "  余额 %s" % _money_text(balance.get("currency"), balance.get("total"))
                if detail_parts:
                    line += "（%s）" % " / ".join(detail_parts)
                lines.append(line)
            if entry.get("is_available") is False:
                lines.append("  账户当前不可用")
            if status in ("ok", "stale") and not balances:
                lines.append("  （接口未返回余额）")
    return "\n".join(lines)


# CLI -------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="poller.py",
        description="采集 OpenCode Go 用量与 DeepSeek 余额，写入不含密钥的状态文件。",
    )
    parser.add_argument("--version", action="version", version="ai-quota %s" % VERSION)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="采集一次并写入状态文件（默认）")
    sub.add_parser("status", help="打印当前状态")
    sub.add_parser("demo", help="写入演示数据，用于预览 Desklet")
    args = parser.parse_args(argv)
    command = args.command or "run"
    paths = build_paths()

    if command == "status":
        state = load_state(paths)
        print(format_state(state))
        return 0 if state else 1

    if command == "demo":
        with acquire_lock(paths) as locked:
            if not locked:
                print("另一个采集进程正在运行，本次跳过。")
                return 0
            state = build_demo_state()
            save_state(state, paths)
        print("已写入演示数据：%s" % paths.state_file)
        print(format_state(state))
        return 0

    with acquire_lock(paths) as locked:
        if not locked:
            print("另一个采集进程正在运行，本次跳过。")
            return 0
        try:
            state = poll_once(paths)
        except Exception as exc:  # disk full, permission denied, ...
            print("采集失败：%s" % type(exc).__name__, file=sys.stderr)
            return 1
    print(format_state(state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
