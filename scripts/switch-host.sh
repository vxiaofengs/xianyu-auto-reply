#!/bin/bash
# 双机协同脚本：定时热同步 + 家里离线飞书告警 + 一键主备互切
#
# 用法：
#   ./scripts/switch-host.sh status          查看双机运行状态与最近热同步时间
#   ./scripts/switch-host.sh sync            从家里主节点拉取最新数据库到本地 + 离线检测告警
#   ./scripts/switch-host.sh to-local        一键切换到本机（公司电脑）接管运行
#   ./scripts/switch-host.sh to-home         一键切回家里主节点运行（同步本机最新数据回去）
#   ./scripts/switch-host.sh install-cron    安装每 10 分钟自动热同步 + 离线告警 LaunchAgent
#   ./scripts/switch-host.sh uninstall-cron  卸载自动热同步 LaunchAgent

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SYNC_ENV="$HOME/.config/xianyu-sync.env"
STATE_DIR="$HOME/.cache/xianyu-hotsync"
STATE_FILE="$STATE_DIR/state.env"
LOG_FILE="$STATE_DIR/hotsync.log"
PLIST_LABEL="local.xianyu.hotsync"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"
DB_NAME="xianyu_auto_reply"

# 默认配置（可在 ~/.config/xianyu-sync.env 或 XianyuKeeper/config.env 中覆盖）
KEEPER_CONFIG="$HOME/Library/Application Support/XianyuKeeper/config.env"
HOME_SSH="vxiaofengs@100.120.162.79"
HOME_IP="100.120.162.79"
HOME_PORT="9000"
HOME_SSH_KEY="$HOME/.ssh/id_ed25519"
LOCAL_MYSQL_BIN="/opt/homebrew/opt/mysql@8.4/bin"
OFFLINE_THRESHOLD=2

if [ -f "$KEEPER_CONFIG" ]; then source "$KEEPER_CONFIG"; fi
if [ -f "$SYNC_ENV" ]; then source "$SYNC_ENV"; fi
HOME_SSH="${PEER_SSH:-$HOME_SSH}"
HOME_IP="${PEER_IP:-$HOME_IP}"
HOME_PORT="${PEER_PORT:-$HOME_PORT}"
LOCAL_MYSQL_BIN="${MYSQL_BIN:-${BREW_PREFIX:-/opt/homebrew}/opt/mysql@8.4/bin}"
mkdir -p "$STATE_DIR"

SSH_OPTS=(-i "$HOME_SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=2)

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

load_state() {
  FAIL_COUNT=0
  OFFLINE_ALERTED=0
  LAST_SYNC_AT="从未同步"
  if [ -f "$STATE_FILE" ]; then source "$STATE_FILE"; fi
}

save_state() {
  cat > "$STATE_FILE" <<EOF
FAIL_COUNT=$FAIL_COUNT
OFFLINE_ALERTED=$OFFLINE_ALERTED
LAST_SYNC_AT="$LAST_SYNC_AT"
EOF
}

set_local_mode() {
  local mode="$1"
  mkdir -p "$(dirname "$KEEPER_CONFIG")"
  if [ -f "$KEEPER_CONFIG" ] && grep -qE '^KEEPER_MODE=' "$KEEPER_CONFIG"; then
    sed -i '' -E "s|^KEEPER_MODE=.*|KEEPER_MODE=\"$mode\"|" "$KEEPER_CONFIG"
  else
    printf 'KEEPER_MODE="%s"\n' "$mode" >> "$KEEPER_CONFIG"
  fi
  # 若菜单栏 App 正在运行，发 SIGUSR1 热切换模式（不退出图标）；否则仅在 active 时拉起
  if pgrep -x XianyuKeeper >/dev/null 2>&1; then
    pkill -USR1 -x XianyuKeeper 2>/dev/null || true
  elif [ "$mode" = "active" ]; then
    open -a "/Applications/闲鱼助手.app"
  fi
}

set_home_mode() {
  local mode="$1"
  ssh "${SSH_OPTS[@]}" "$HOME_SSH" "
    CFG=\"\$HOME/Library/Application Support/XianyuKeeper/config.env\"
    mkdir -p \"\$(dirname \"\$CFG\")\"
    if [ -f \"\$CFG\" ] && grep -qE '^KEEPER_MODE=' \"\$CFG\"; then
      sed -i '' -E 's|^KEEPER_MODE=.*|KEEPER_MODE=\"$mode\"|' \"\$CFG\"
    else
      printf 'KEEPER_MODE=\"%s\"\n' '$mode' >> \"\$CFG\"
    fi
    if pgrep -x XianyuKeeper >/dev/null 2>&1; then
      pkill -USR1 -x XianyuKeeper 2>/dev/null || true
    elif [ '$mode' = 'active' ]; then
      open -a '/Applications/闲鱼助手.app'
    fi
  " 2>/dev/null || true
}

is_local_running() {
  # 本机真正处于激活运行态（8089 后台接口在监听，或非 standby 模式下的 XianyuKeeper）
  curl -sf --max-time 2 "http://127.0.0.1:8089/health" >/dev/null 2>&1 || \
    ( [ "${KEEPER_MODE:-active}" != "standby" ] && pgrep -x XianyuKeeper >/dev/null 2>&1 )
}

is_home_http_ok() {
  curl -sf --max-time 6 "http://${HOME_IP}:${HOME_PORT}/" >/dev/null 2>&1
}

is_home_ssh_ok() {
  ssh "${SSH_OPTS[@]}" "$HOME_SSH" "echo ok" >/dev/null 2>&1
}

send_feishu_alert() {
  local text="$1"
  local py="$REPO_DIR/backend-web/.venv/bin/python"
  [ -x "$py" ] || py="$(command -v python3)"
  local webhook
  webhook="$("$LOCAL_MYSQL_BIN/mysql" -uroot -N -B "$DB_NAME" -e \
    "SELECT config FROM xy_notification_channels WHERE type='feishu' AND enabled=1 AND is_deleted=0 ORDER BY id ASC LIMIT 1;" 2>/dev/null \
    | "$py" -c 'import sys, json
raw = sys.stdin.read().strip()
if not raw: sys.exit(0)
try:
    d = json.loads(raw)
    print(d.get("webhook_url") or d.get("webhook") or d.get("url") or "")
except Exception:
    pass' 2>/dev/null || true)"
  if [ -z "$webhook" ]; then
    log "未找到已启用的飞书通知渠道，跳过飞书告警"
    return 0
  fi
  "$py" - "$webhook" "$text" <<'PY' >/dev/null 2>&1 || true
import json, sys, urllib.request
url, text = sys.argv[1], sys.argv[2]
data = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
urllib.request.urlopen(req, timeout=10).read()
PY
}

pull_db_from_home() {
  local tmp_gz
  tmp_gz="$(mktemp /tmp/xianyu-pull-XXXXXX.sql.gz)"
  trap 'rm -f "$tmp_gz"' RETURN
  ssh "${SSH_OPTS[@]}" "$HOME_SSH" '
    source "$HOME/Library/Application Support/XianyuKeeper/config.env"
    MYSQL_BIN="${MYSQL_BIN:-$BREW_PREFIX/opt/mysql@8.4/bin}"
    "$MYSQL_BIN/mysqldump" -uroot --single-transaction --routines --triggers \
      --default-character-set=utf8mb4 --set-gtid-purged=OFF xianyu_auto_reply | gzip -9
  ' > "$tmp_gz"
  [ -s "$tmp_gz" ] || { log "拉取到的数据库备份为空"; return 1; }
  "$LOCAL_MYSQL_BIN/mysql" -uroot -e "CREATE DATABASE IF NOT EXISTS $DB_NAME CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
  gunzip -c "$tmp_gz" | "$LOCAL_MYSQL_BIN/mysql" -uroot --default-character-set=utf8mb4 "$DB_NAME"
  local sz
  sz="$(du -h "$tmp_gz" | cut -f1 | tr -d ' ')"
  log "已从家里主节点热同步数据库到本地（${sz}）"
}

push_db_to_home() {
  local tmp_gz
  tmp_gz="$(mktemp /tmp/xianyu-push-XXXXXX.sql.gz)"
  trap 'rm -f "$tmp_gz"' RETURN
  "$LOCAL_MYSQL_BIN/mysqldump" -uroot --single-transaction --routines --triggers \
    --default-character-set=utf8mb4 --set-gtid-purged=OFF "$DB_NAME" | gzip -9 > "$tmp_gz"
  [ -s "$tmp_gz" ] || { log "导出本地数据库失败"; return 1; }
  local sz
  sz="$(du -h "$tmp_gz" | cut -f1 | tr -d ' ')"
  ssh "${SSH_OPTS[@]}" "$HOME_SSH" '
    set -euo pipefail
    source "$HOME/Library/Application Support/XianyuKeeper/config.env"
    MYSQL_BIN="${MYSQL_BIN:-$BREW_PREFIX/opt/mysql@8.4/bin}"
    "$MYSQL_BIN/mysql" -uroot -e "CREATE DATABASE IF NOT EXISTS xianyu_auto_reply CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
    gunzip -c | "$MYSQL_BIN/mysql" -uroot --default-character-set=utf8mb4 xianyu_auto_reply
  ' < "$tmp_gz"
  log "已将本机最新数据库推送并导入家里主节点（${sz}）"
}

stop_local_app() {
  osascript -e 'tell application "闲鱼助手" to quit' 2>/dev/null || true
  pkill -x XianyuKeeper 2>/dev/null || true
  sleep 2
}

stop_home_app() {
  ssh "${SSH_OPTS[@]}" "$HOME_SSH" '
    osascript -e "tell application \"闲鱼助手\" to quit" 2>/dev/null || true
    pkill -x XianyuKeeper 2>/dev/null || true
  ' 2>/dev/null || true
  sleep 2
}

cmd_status() {
  load_state
  local local_st="已停止" home_st="离线 / 不可达"
  if is_local_running; then
    local_st="激活运行中 (http://127.0.0.1:9000)"
  elif pgrep -x XianyuKeeper >/dev/null 2>&1; then
    local_st="待机常驻中（仅操作端，本地服务未启）"
  fi
  if is_home_http_ok; then
    home_st="激活运行中 (http://${HOME_IP}:${HOME_PORT})"
  elif is_home_ssh_ok; then
    home_st="电脑在线（待机或未启动）"
  fi
  echo "本机（公司电脑）：$local_st"
  echo "对端节点（${HOME_IP}）：${home_st}"
  echo "最近热同步时间：${LAST_SYNC_AT}（连续失败次数：${FAIL_COUNT}）"
  if launchctl print "gui/$(id -u)/$PLIST_LABEL" >/dev/null 2>&1; then
    echo "定时热同步任务：已启用（每 10 分钟）"
  else
    echo "定时热同步任务：未启用"
  fi
}

cmd_sync() {
  load_state
  if is_local_running; then
    log "本机闲鱼助手正在主跑中，跳过从家里拉取（避免覆盖本机新数据）"
    exit 0
  fi

  if is_home_http_ok; then
    if pull_db_from_home; then
      if [ "$OFFLINE_ALERTED" = "1" ]; then
        send_feishu_alert "✅ 【闲鱼助手恢复通知】家里主节点 (${HOME_IP}:${HOME_PORT}) 已恢复在线，配置热同步已恢复正常。"
      fi
      FAIL_COUNT=0
      OFFLINE_ALERTED=0
      LAST_SYNC_AT="$(date '+%Y-%m-%d %H:%M:%S')"
      save_state
      exit 0
    fi
  fi

  FAIL_COUNT=$((FAIL_COUNT + 1))
  log "家里主节点不可达（连续第 ${FAIL_COUNT} 次检测失败）"
  if [ "$FAIL_COUNT" -ge "$OFFLINE_THRESHOLD" ] && [ "$OFFLINE_ALERTED" != "1" ]; then
    send_feishu_alert "⚠️ 【闲鱼助手离线告警】
家里主节点 (${HOME_IP}:${HOME_PORT}) 已连续 ${FAIL_COUNT} 次检测离线！
如需在当前电脑一键接管运行，请在终端执行：
${REPO_DIR}/scripts/switch-host.sh to-local
（最近热同步时间：${LAST_SYNC_AT}）"
    OFFLINE_ALERTED=1
    log "已发送飞书离线告警"
  fi
  save_state
}

cmd_to_local() {
  load_state
  log "==> 开始切换到本机激活接管..."
  if is_home_ssh_ok; then
    log "对端 SSH 可达，先将对端转为待机模式并拉取最后一次快照..."
    set_home_mode "standby"
    sleep 3
    pull_db_from_home || log "拉取最后快照失败，将使用上次热同步数据"
    LAST_SYNC_AT="$(date '+%Y-%m-%d %H:%M:%S')"
    save_state
  else
    log "对端当前离线，直接使用最近热同步数据（${LAST_SYNC_AT}）接管"
  fi

  set_local_mode "active"
  log "已将本机切为激活态，等待服务就绪..."
  for _ in $(seq 1 20); do
    if curl -sf --max-time 3 "http://127.0.0.1:9000/" >/dev/null 2>&1; then
      log "✅ 切换完成！本机激活运行中：http://127.0.0.1:9000"
      exit 0
    fi
    sleep 2
  done
  log "本机已切为激活态（网页端口仍在初始化，请稍候访问 http://127.0.0.1:9000）"
}

cmd_to_home() {
  load_state
  log "==> 开始切回对端主节点（${HOME_IP}）..."
  if ! is_home_ssh_ok; then
    log "✗ 无法 SSH 连接到对端（${HOME_SSH}），请确认对方已开机且 Tailscale 在线"
    exit 1
  fi
  set_local_mode "standby"
  set_home_mode "standby"
  sleep 3
  push_db_to_home
  set_home_mode "active"
  log "已将对端切为激活态、本机转为待机常驻，等待对端服务就绪..."
  for _ in $(seq 1 25); do
    if is_home_http_ok; then
      FAIL_COUNT=0
      OFFLINE_ALERTED=0
      LAST_SYNC_AT="$(date '+%Y-%m-%d %H:%M:%S')"
      save_state
      log "✅ 切换完成！对端激活运行中：http://${HOME_IP}:${HOME_PORT}，本机已转待机操作端"
      exit 0
    fi
    sleep 2
  done
  log "对端已切为激活态（请稍候访问 http://${HOME_IP}:${HOME_PORT}）"
}

cmd_install_cron() {
  mkdir -p "$HOME/Library/LaunchAgents" "$STATE_DIR"
  cat > "$PLIST_PATH" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$PLIST_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$REPO_DIR/scripts/switch-host.sh</string>
    <string>sync</string>
  </array>
  <key>StartInterval</key><integer>600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$LOG_FILE</string>
  <key>StandardErrorPath</key><string>$LOG_FILE</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/$PLIST_LABEL" >/dev/null 2>&1 || true
  sleep 1
  launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
  log "✅ 已安装定时热同步与离线告警任务（每 10 分钟自动执行）"
}

cmd_uninstall_cron() {
  launchctl bootout "gui/$(id -u)/$PLIST_LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST_PATH"
  log "已卸载定时热同步任务"
}

case "${1:-status}" in
  status)         cmd_status ;;
  sync)           cmd_sync ;;
  to-local)       cmd_to_local ;;
  to-home)        cmd_to_home ;;
  install-cron)   cmd_install_cron ;;
  uninstall-cron) cmd_uninstall_cron ;;
  *)
    sed -n '4,10p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
