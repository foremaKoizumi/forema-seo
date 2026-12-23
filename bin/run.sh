#!/bin/bash
# cron から呼ぶ入口。  bin/run.sh daily | weekly | keywords | poll
#   daily : GSC 取得 → 異常検知（異常時だけ Slack）
#   weekly: GSC 取得 → 週次分析（claude -p）→ Slack・tasks.csv → バックアップ → 下書き・調査（承認制）
#   keywords: 未開拓キーワード発掘（毎月1日・15日）→ Slack・history.csv
#   poll  : 承認待ちの確認（10分ごと）。何も無ければ何も書かずに終わる
# 失敗したら Slack にエラーを通知する。ログは logs/YYYYMMDD_<job>.log（90日で削除）
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
JOB=${1:?daily か weekly か keywords か poll を指定}
mkdir -p logs data
LOG="logs/$(date +%Y%m%d)_${JOB}.log"
PY=.venv/bin/python

if [ "$JOB" = poll ]; then
  # 週次・日次の最中なら今回は見送る（10分後にまた来る）
  exec 9>data/.run.lock
  flock -w 5 9 || exit 0
  OUT=$("$PY" app/approve.py 2>&1); RC=$?
  OUT2=$("$PY" app/keywords_reply.py 2>&1); RC2=$?
  [ -n "$OUT2" ] && OUT="${OUT:+$OUT$'\n'}$OUT2"
  [ $RC -eq 0 ] && RC=$RC2
  [ -n "$OUT" ] && { echo "=== $(date '+%F %T') poll"; echo "$OUT"; } >>"$LOG"
  MARK=data/.poll_error_notified
  if [ $RC -ne 0 ]; then
    echo "FAILED($RC): approve.py / keywords_reply.py" >>"$LOG"
    # 同じ失敗を10分ごとに通知しないよう、通知は6時間に1回まで
    if [ ! -e "$MARK" ] || [ -n "$(find "$MARK" -mmin +360)" ]; then
      "$PY" app/slack_post.py --error poll "$LOG" && touch "$MARK"
    fi
    exit 1
  fi
  rm -f "$MARK"
  exit 0
fi

exec >>"$LOG" 2>&1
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
          run "$PY" app/backup.py
          run "$PY" app/draft.py ;;
  keywords) run "$PY" app/keywords.py ;;
  *) echo "不明なジョブ: $JOB"; exit 2 ;;
esac

find logs -name '*.log' -mtime +90 -delete
find work -name 'weekly_*' -mtime +180 -delete 2>/dev/null
find work -name 'keywords_*' -mtime +400 -delete 2>/dev/null
find work -name 'investigate_*' -mtime +180 -delete 2>/dev/null
echo "=== $(date '+%F %T') done $JOB"
