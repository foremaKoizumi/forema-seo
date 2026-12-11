"""日次の異常検知（Claude は使わない）。異常がある時だけ Slack に通知する。

ルール（閾値は config.toml の [anomaly]）:
  week  直近7日のクリック合計が、その前の7日より week_drop 以上減った
  day   最新の1日のクリックが、その前7日の平均より day_drop 以上減った（サイト停止・除外などの事故）
  stale GSC の確定データが stale_days 日より古いまま（取得が止まっている）
同じルールの通知は cooldown_days の間は繰り返さない。

使い方:
  python app/anomaly_check.py                 # 通常（cron から）
  python app/anomaly_check.py --dry-run       # 送らずに文面を表示（記録もしない）
  python app/anomaly_check.py --week-drop -1 --day-drop -1 --force   # 試験: 必ず通知が出る（実際に送る。間隔制限も無視）
"""
from __future__ import annotations

import argparse
from datetime import datetime

from common import JST, connect_db, deliver, load_config, log, pct, s2d, shift, today_gsc


def site_clicks(conn, start: str, end: str) -> tuple[int, int, int]:
    """期間のクリック合計・表示回数合計・日数。"""
    row = conn.execute("SELECT COALESCE(SUM(clicks),0), COALESCE(SUM(impressions),0), COUNT(DISTINCT date) "
                       "FROM site_daily WHERE date BETWEEN ? AND ?", (start, end)).fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def page_drops(conn, cur: tuple[str, str], prev: tuple[str, str], n: int = 3) -> list[str]:
    rows = conn.execute("""
        SELECT normpage(page) p,
               SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
               SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pv
        FROM page_daily WHERE date BETWEEN ? AND ? GROUP BY p ORDER BY (c - pv) ASC LIMIT ?""",
                        (*cur, *prev, prev[0], cur[1], n)).fetchall()
    return [f"`{p}` {pv}→{c}" for p, c, pv in rows if c < pv]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="間隔制限（cooldown）を無視する")
    ap.add_argument("--week-drop", type=float)
    ap.add_argument("--day-drop", type=float)
    args = ap.parse_args()

    cfg = load_config()
    a = cfg["anomaly"]
    week_drop = a["week_drop"] if args.week_drop is None else args.week_drop
    day_drop = a["day_drop"] if args.day_drop is None else args.day_drop
    conn = connect_db(cfg)

    last = conn.execute("SELECT MAX(date) FROM site_daily").fetchone()[0]
    if last is None:
        log("データがありません")
        return
    findings: list[tuple[str, str]] = []

    # stale: 取得が止まっていないか
    age = (today_gsc() - s2d(last)).days
    if age > a["stale_days"]:
        findings.append(("stale", f"GSC の確定データが {age}日前（{last}）で止まっています。取得処理か GSC 側を確認してください。"))

    # week: 直近7日 vs その前7日
    cur = (shift(last, -6), last)
    prev = (shift(last, -13), shift(last, -7))
    c, ci, cn = site_clicks(conn, *cur)
    p, pi, pn = site_clicks(conn, *prev)
    log(f"直近7日 {cur[0]}〜{cur[1]}: {c}クリック / その前7日: {p}クリック（{pct(c, p)}）")
    if cn == 7 and pn == 7 and p > 0 and c <= p * (1 - week_drop):
        lines = [f"直近7日（{cur[0]}〜{cur[1]}）のクリックが {p} → *{c}*（{pct(c, p)}）。表示回数 {pi} → {ci}（{pct(ci, pi)}）"]
        drops = page_drops(conn, cur, prev)
        if drops:
            lines.append("減少の大きいページ（検索語が分かる分のみ）: " + "、".join(drops))
        findings.append(("week", "\n".join(lines)))

    # day: 最新の1日 vs その前7日の平均
    d, _, dn = site_clicks(conn, last, last)
    b, _, bn = site_clicks(conn, shift(last, -7), shift(last, -1))
    base = b / bn if bn else 0
    log(f"最新日 {last}: {d}クリック / その前7日の平均: {base:.1f}")
    if dn == 1 and bn == 7 and base > 0 and d <= base * (1 - day_drop):
        findings.append(("day", f"{last} のクリックが *{d}*（その前7日の平均 {base:.1f} から {pct(d, base)}）。"
                                "サイトの停止、noindex、検索結果からの除外などが起きていないか確認してください。"))

    # 間隔制限
    now = datetime.now(JST)
    to_send = []
    for rule, text in findings:
        recent = conn.execute("SELECT MAX(sent_at) FROM alerts WHERE rule = ?", (rule,)).fetchone()[0]
        if recent and not args.force and (now - datetime.fromisoformat(recent)).days < a["cooldown_days"]:
            log(f"{rule}: 異常あり。ただし {recent} に通知済みなので今回は送らない")
            continue
        to_send.append((rule, text))

    if not to_send:
        log("通知なし" if not findings else "通知なし（間隔制限）")
        return

    is_test = args.week_drop is not None or args.day_drop is not None
    msg = ("【試験・閾値を変更して実行】" if is_test else "") + \
        ":rotating_light: *fore-ma.com 検索流入の異常*（GSC 確定データ {} まで・日付は米国太平洋時間）\n".format(last)
    msg += "\n".join(f"• {t}" for _, t in to_send)
    sent = deliver(cfg, msg, args.dry_run)
    if sent and not is_test:  # 試験の通知は記録しない（本物の通知が間隔制限で止まらないように）
        with conn:
            conn.executemany("INSERT INTO alerts (rule, data_date, sent_at, message) VALUES (?,?,?,?)",
                             [(r, last, now.isoformat(timespec="seconds"), t) for r, t in to_send])


if __name__ == "__main__":
    main()
