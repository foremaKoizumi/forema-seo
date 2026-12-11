#!/bin/bash
# cron から呼ぶ入口。  bin/run.sh daily | weekly
#   daily : GSC 取得 → 異常検知（異常時だけ Slack）
#   weekly: GSC 取得 → 週次分析（claude -p）→ Slack・tasks.csv → バックアップ
# 失敗したら Slack にエラーを通知する。ログは logs/YYYYMMDD_<job>.log（90日で削除）
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
JOB=${1:?daily か weekly を指定}
mkdir -p logs data
LOG="logs/$(date +%Y%m%d)_${JOB}.log"
exec >>"$LOG" 2>&1
PY=.venv/bin/python

echo "=== $(date '+%F %T') start $JOB"
notify_error() { "$PY" app/slack_post.py --error "$JOB" "$LOG" || echo "Slack へのエラー通知にも失敗"; }
run() {
  echo "--- $*"
  "$@" || { echo "FAILED($?): $*"; notify_error; exit 1; }
}

# 日次と週次が重ならないように（月曜は 7:00 の日次が終わるのを待つ）
exec 9>data/.run.lock
flock -w 1800 9 || { echo "ロック待ちタイムアウト"; notify_error; exit 1; }

case "$JOB" in
  daily)  run "$PY" app/fetch_gsc.py
          run "$PY" app/anomaly_check.py ;;
  weekly) run "$PY" app/fetch_gsc.py
          run "$PY" app/weekly.py
          run "$PY" app/backup.py ;;
  *) echo "不明なジョブ: $JOB"; exit 2 ;;
esac

find logs -name '*.log' -mtime +90 -delete
find work -name 'weekly_*' -mtime +180 -delete 2>/dev/null
echo "=== $(date '+%F %T') done $JOB"
