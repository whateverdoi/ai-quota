#!/usr/bin/env bash
# Install / update the AI 额度 Cinnamon desklet and its collector.
# Everything goes into the current user's home directory; no root needed.

set -euo pipefail

UUID="ai-quota@local"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
DESKLET_DIR="$DATA_HOME/cinnamon/desklets/$UUID"
APP_DIR="$DATA_HOME/ai-quota"
DESKLET_X="${AI_QUOTA_DESKLET_X:-120}"
DESKLET_Y="${AI_QUOTA_DESKLET_Y:-100}"

DEMO=0
ENABLE=1

usage() {
    cat <<'EOF'
用法: ./install.sh [--demo] [--no-enable]

  --demo       安装后写入演示数据（不访问真实接口），方便先预览卡片
  --no-enable  只复制文件，不自动把 Desklet 放到桌面
  -h, --help   显示本帮助

可用环境变量：
  AI_QUOTA_DESKLET_X / AI_QUOTA_DESKLET_Y  自动添加 Desklet 时的位置（默认 120 / 100）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --demo) DEMO=1 ;;
        --no-enable) ENABLE=0 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

PYTHON="$(command -v python3 || true)"
if [ -z "$PYTHON" ]; then
    echo "错误：找不到 python3，请先安装 Python 3。" >&2
    exit 1
fi

enable_desklet() {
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
        echo "未找到带 PyGObject 的 Python，无法自动把 Desklet 放到桌面。" >&2
        return 1
    fi
    "$helper_py" - "$UUID" "$DESKLET_X" "$DESKLET_Y" <<'PY'
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio

uuid, x, y = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
settings = Gio.Settings.new("org.cinnamon")
enabled = list(settings.get_strv("enabled-desklets"))
for entry in enabled:
    if entry.split(":", 1)[0] == uuid:
        print("Desklet 已经在桌面上了（%s）。" % entry)
        sys.exit(0)

desklet_id = settings.get_int("next-desklet-id")
settings.set_int("next-desklet-id", desklet_id + 1)
enabled.append("%s:%d:%d:%d" % (uuid, desklet_id, x, y))
settings.set_strv("enabled-desklets", enabled)
settings.sync()
print("已把 Desklet 添加到桌面（id %d，位置 %d,%d）。" % (desklet_id, x, y))
PY
}

echo "1/4 复制 Desklet 到 $DESKLET_DIR"
mkdir -p "$DESKLET_DIR"
for file in metadata.json desklet.js settings-schema.json stylesheet.css; do
    cp -f "$SCRIPT_DIR/desklet/$UUID/$file" "$DESKLET_DIR/$file"
done

echo "2/4 复制采集器到 $APP_DIR"
mkdir -p "$APP_DIR"
cp -f "$SCRIPT_DIR/poller/poller.py" "$APP_DIR/poller.py"
cp -f "$SCRIPT_DIR/poller/providers.py" "$APP_DIR/providers.py"
cp -f "$SCRIPT_DIR/fixtures/state-demo.json" "$APP_DIR/state-demo.json"
chmod 755 "$APP_DIR/poller.py"
chmod 644 "$APP_DIR/providers.py" "$APP_DIR/state-demo.json"

echo "3/4 运行首次采集"
if [ "$DEMO" -eq 1 ]; then
    "$PYTHON" "$APP_DIR/poller.py" demo >/dev/null
else
    if ! "$PYTHON" "$APP_DIR/poller.py" run >/dev/null; then
        echo "警告：首次采集失败，卡片会显示失败原因；登录后点刷新即可重试。" >&2
    fi
fi

if [ "$ENABLE" -eq 1 ]; then
    echo "4/4 把 Desklet 添加到桌面"
    if ! enable_desklet; then
        echo "请手动添加：右键桌面 → 添加 Desklet（桌面小工具）→ 选择「AI 额度」。" >&2
    fi
else
    echo "4/4 跳过自动添加到桌面（--no-enable）"
    echo "请手动添加：右键桌面 → 添加 Desklet（桌面小工具）→ 选择「AI 额度」。"
fi

echo
echo "完成。"
echo "  查看状态：$PYTHON \"$APP_DIR/poller.py\" status"
echo "  调整外观：右键卡片 → 配置（刷新间隔、显示剩余/已用、宽度、不透明度）"
