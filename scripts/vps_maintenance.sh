#!/usr/bin/env bash
# VPS 例行维护（2026-11-29）：给各磁盘增长源封顶，免人工清理；不碰出刊功能。
#
# 用法:
#   vps_maintenance.sh install   一次性（幂等，root）：journald 限额
#   vps_maintenance.sh weekly    cron 每周一 02:30（避开五批与翻牌）：
#                                库在线备份 → codex 会话保留窗 → 日志月切 → 磁盘报告
#
# 增长源与口径（2026-11-29 体检：/ 已用 17G/38G）：
#   - journald 3.6G：几乎全是公网 SSH 爆破噪音（root 仅密钥登录、无密码账号，纯噪音）
#     → SystemMaxUse=500M
#   - .codex/sessions 6.8G、月涨 ~1.5G（每次 codex exec 一份 rollout 录像）
#     → 保留 30 天（超时类事故回放 rollout 排查够用，见 03 日志 10-22 条）
#   - .codex/state_5.sqlite 1.1G、月涨 ~220MB（codex 内部会话索引，提示词全文存三遍）
#     → codex 内部数据不动，只在报告里盯着
#   - data/logs/*.log：原每月 tail -c 1M 截断（只剩约一个月历史）
#     → logrotate 月切 + 压缩留 6 个月（状态文件在 data/logs，不装进 /etc）
#   - data/rebas.sqlite 是唯一正本、此前没有例行备份（只有迁移前手动 .bak）
#     → 每周 sqlite 在线备份 API（与批次并发安全）+ quick_check + zstd，留 4 份
#     （注：同机备份只防误操作/坏迁移，不防整机丢失）

set -euo pipefail
export TZ=America/Chicago
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

SESSIONS_KEEP_DAYS=30
BACKUP_KEEP=4
BACKUP_DIR="$ROOT/data/backups"
LOG_DIR="$ROOT/data/logs"
DISK_WARN_PCT=85

install_system() {
  echo "== journald 限额 500M =="
  mkdir -p /etc/systemd/journald.conf.d
  printf '[Journal]\nSystemMaxUse=500M\n' > /etc/systemd/journald.conf.d/rebas.conf
  systemctl restart systemd-journald
  journalctl --vacuum-size=500M 2>&1 | tail -1
  journalctl --disk-usage
}

backup_db() {
  mkdir -p "$BACKUP_DIR"
  local stamp out
  stamp="$(date +%Y%m%d)"
  out="$BACKUP_DIR/rebas-$stamp.sqlite"
  # 在线备份 API：拿读快照逐页拷，WAL 下与批次写入并发安全，无需等 cron.lock。
  # 调用方用 `backup_db || …` 兜底，函数体内 set -e 失效——每步显式判失败
  if ! .venv/bin/python - "$ROOT/data/rebas.sqlite" "$out" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
ok = dst.execute("PRAGMA quick_check").fetchone()[0]
dst.close(); src.close()
if ok != "ok":
    sys.exit(f"备份 quick_check 失败: {ok}")
PY
  then
    rm -f -- "$out"; return 1
  fi
  rm -f -- "$out.zst"
  if ! zstd -q --rm -T0 -10 "$out"; then
    rm -f -- "$out" "$out.zst"; return 1
  fi
  echo "[backup] $(du -h "$out.zst" | cut -f1) $out.zst"
  # 只滚动本脚本产出的 rebas-YYYYMMDD 备份（成功落盘后才滚，失败不会删光旧备份）；
  # 迁移前手动 .bak-* 不在此列
  { ls -1t "$BACKUP_DIR"/rebas-*.sqlite.zst 2>/dev/null || true; } \
    | tail -n +$((BACKUP_KEEP + 1)) \
    | while read -r f; do rm -f -- "$f"; echo "[backup] 滚出 $f"; done
}

prune_codex_sessions() {
  local dir="$ROOT/.codex/sessions"
  [ -d "$dir" ] || return 0
  local n
  n=$(find "$dir" -type f -mtime +"$SESSIONS_KEEP_DAYS" -print -delete | wc -l)
  find "$dir" -mindepth 1 -type d -empty -delete
  echo "[codex] 清理 ${SESSIONS_KEEP_DAYS} 天前会话录像 $n 个"
}

rotate_logs() {
  local conf="$LOG_DIR/.logrotate.conf"
  # copytruncate：cron 以 >> 追加写，截断后续写从头开始，不用通知写入方
  cat > "$conf" <<EOF
$LOG_DIR/batch.log $LOG_DIR/paced.log $LOG_DIR/maintenance.log {
    monthly
    rotate 6
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    dateext
    dateformat -%Y%m%d
}
EOF
  /usr/sbin/logrotate -s "$LOG_DIR/.logrotate.state" "$conf"
}

report() {
  local pct
  pct=$(df --output=pcent / | tail -1 | tr -dc '0-9')
  echo "[disk] / ${pct}% | $(du -sh "$ROOT/.codex/sessions" 2>/dev/null | cut -f1) sessions" \
       "| $(du -sh "$ROOT/.codex/state_5.sqlite" 2>/dev/null | cut -f1) codex-state" \
       "| $(du -sh "$ROOT/data/rebas.sqlite" | cut -f1) db" \
       "| $(du -sh "$BACKUP_DIR" 2>/dev/null | cut -f1) backups" \
       "| $(journalctl --disk-usage 2>/dev/null | grep -oE '[0-9.]+[KMGT]' | head -1) journal"
  if [ "$pct" -ge "$DISK_WARN_PCT" ]; then
    echo "[disk] WARNING: 根分区 ${pct}% ≥ ${DISK_WARN_PCT}%，需人工排查"
  fi
}

case "${1:-}" in
  install) install_system ;;
  weekly)
    echo "=== maintenance $(date '+%F %T %Z') ==="
    backup_db || echo "[backup] 失败（不阻断其余清理）"
    prune_codex_sessions
    rotate_logs
    report
    echo "=== maintenance done $(date '+%F %T %Z') ==="
    ;;
  *) echo "用法: vps_maintenance.sh <install|weekly>" >&2; exit 1 ;;
esac
