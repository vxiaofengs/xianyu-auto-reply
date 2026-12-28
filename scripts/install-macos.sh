#!/bin/bash
# macOS 一键安装 / 迁移脚本（支持全新部署与完整配置迁移）
#
# 用法：
#   1. 在旧电脑导出完整迁移包（含数据库、账号 Cookie、卡券、飞书通知、macat 配置、静态文件）：
#      ./scripts/install-macos.sh --export ~/Desktop/xianyu-migration.tar.gz
#
#   2. 在新电脑一键安装并导入迁移包（全自动完成环境安装 + 数据恢复 + 启动菜单栏 App）：
#      ./scripts/install-macos.sh --import ~/Desktop/xianyu-migration.tar.gz
#      （加 --remote 可同时开启局域网 / Tailscale 远程访问管理后台，监听 0.0.0.0:9000）
#
#   3. 在新电脑仅一键安装（不导入迁移包，自动加载仓库内的脱敏默认配置）：
#      ./scripts/install-macos.sh [--remote]

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SUPPORT="$HOME/Library/Application Support/XianyuKeeper"
CONFIG="$SUPPORT/config.env"
SETUP_SH="$REPO_DIR/mac-keeper/Resources/setup.sh"
DATA_SH="$REPO_DIR/mac-keeper/Resources/data.sh"

MODE="install"
ARCHIVE=""
ENABLE_REMOTE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --export)
      MODE="export"
      ARCHIVE="${2:-$HOME/Desktop/xianyu-migration-$(date +%Y%m%d-%H%M%S).tar.gz}"
      shift 2 || shift
      ;;
    --import)
      MODE="import"
      ARCHIVE="${2:?请指定迁移包路径，例如 --import ~/Desktop/xianyu-migration.tar.gz}"
      shift 2
      ;;
    --remote)
      ENABLE_REMOTE=1
      shift
      ;;
    -h|--help)
      sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 1
      ;;
  esac
done

if [ "$MODE" = "export" ]; then
  echo "==> 导出本机完整配置与数据到: $ARCHIVE"
  bash "$DATA_SH" export "$ARCHIVE"
  echo "提示：该迁移包含登录 Cookie、密码与飞书 Webhook，请通过隔空投送/私有渠道传到新电脑，切勿上传公开仓库。"
  exit 0
fi

if [ "$MODE" = "import" ] && [ ! -f "$ARCHIVE" ]; then
  echo "找不到迁移包文件: $ARCHIVE" >&2
  exit 1
fi

echo "==> 1/4 写入程序目录配置: $REPO_DIR"
mkdir -p "$SUPPORT"
if [ -f "$CONFIG" ]; then
  if grep -qE '^REPO_DIR=' "$CONFIG"; then
    sed -i '' -E "s|^REPO_DIR=.*|REPO_DIR=\"$REPO_DIR\"|" "$CONFIG"
  else
    printf 'REPO_DIR="%s"\n' "$REPO_DIR" >> "$CONFIG"
  fi
else
  printf 'REPO_DIR="%s"\n' "$REPO_DIR" > "$CONFIG"
fi

if [ "$ENABLE_REMOTE" = 1 ]; then
  if grep -qE '^FRONTEND_HOST=' "$CONFIG"; then
    sed -i '' -E 's|^FRONTEND_HOST=.*|FRONTEND_HOST="0.0.0.0"|' "$CONFIG"
  else
    printf 'FRONTEND_HOST="0.0.0.0"\n' >> "$CONFIG"
  fi
fi

echo "==> 2/4 安装运行环境（MySQL / Redis / Python / Node / Playwright / 前端依赖）"
bash "$SETUP_SH" install

if [ "$MODE" = "import" ]; then
  echo "==> 3/4 导入迁移包数据: $ARCHIVE"
  osascript -e 'quit app "闲鱼助手"' 2>/dev/null || true
  pkill -x XianyuKeeper 2>/dev/null || true
  sleep 2
  bash "$DATA_SH" import "$ARCHIVE"
else
  echo "==> 3/4 未指定迁移包，跳过数据导入（首次启动将自动加载仓库默认配置）"
fi

echo "==> 4/4 编译并安装 /Applications/闲鱼助手.app"
(cd "$REPO_DIR/mac-keeper" && bash ./build.sh --install)

echo ""
echo "全部完成！管理后台地址：http://127.0.0.1:9000"
