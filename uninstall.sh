#!/usr/bin/env bash
# Remove the AI 额度 Cinnamon desklet, its collector and cached state.
# The optional config directory (~/.config/ai-quota) is kept.

set -euo pipefail

UUID="ai-quota@local"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
DESKLET_DIR="$DATA_HOME/cinnamon/desklets/$UUID"
APP_DIR="$DATA_HOME/ai-quota"
STATE_DIR="$CACHE_HOME/ai-quota"

PYTHON="$(command -v python3 || true)"

remove_from_desktop() {
    local helper_py=""
    local candidate
    for candidate in "$PYTHON" /usr/bin/python3; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -c 'import gi; gi.require_version("Gio", "2.0"); from gi.repository import Gio' >/dev/null 2>&1; then
            helper_py="$candidate"
            break
        fi
    done
    if [ -z "$helper_py" ]; then
        return 1
    fi
    "$helper_py" - "$UUID" <<'PY'
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio

uuid = sys.argv[1]
settings = Gio.Settings.new("org.cinnamon")
enabled = list(settings.get_strv("enabled-desklets"))
kept = [entry for entry in enabled if entry.split(":", 1)[0] != uuid]
if len(kept) != len(enabled):
    settings.set_strv("enabled-desklets", kept)
    settings.sync()
    print("已从桌面移除 Desklet。")
PY
}

if ! remove_from_desktop; then
    echo "提示：无法自动修改 Cinnamon 配置，请右键桌面上的「AI 额度」→ 移除。"
fi

rm -rf -- "$DESKLET_DIR" "$APP_DIR" "$STATE_DIR"
echo "已删除：$DESKLET_DIR"
echo "已删除：$APP_DIR"
echo "已删除：$STATE_DIR"
if [ -d "$CONFIG_HOME/ai-quota" ]; then
    echo "已保留配置目录：$CONFIG_HOME/ai-quota（如不需要请手动删除）"
fi
echo "卸载完成。"
