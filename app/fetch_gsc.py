"""Google Search Console の検索パフォーマンスを取得して SQLite に保存する。

動き:
  1. 対象期間（保持期間16ヶ月〜昨日）について、サイト全体の日別データを1回で取得する。
     ここに出てきた日 = GSC 上で確定済みの日（dataState=final）とみなす。
  2. 確定済みの日のうち「まだ保存していない日」と「直近 recheck_days 日」を取得対象にする。
     初回はこれで16ヶ月分のバックフィルになり、2回目以降は差分だけになる。
  3. 対象日ごとに、サイト全体・ページ別・検索語×ページ明細を取り直し、その日の行を丸ごと置き換える。

使い方:
  python app/fetch_gsc.py                  # 通常（cron から）
  python app/fetch_gsc.py --start 2026-11-01 --end 2026-11-07   # 期間指定（試験用）
  python app/fetch_gsc.py --check          # 接続確認だけ（見えるプロパティを表示）
"""
from __future__ import annotations

import argparse
import time
from datetime import date, datetime, timedelta

from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from common import GSC_TZ, JST, connect_db, die, load_config, log

SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]  # 読み取り専用
NUM_RETRIES = 5  # 429・5xx・通信エラーは googleapiclient が指数バックオフで再試行する


class Gsc:
    def __init__(self, cfg: dict):
        g = cfg["gsc"]
        if g.get("auth", "service_account") == "oauth":
            # 更新用トークンからアクセストークンを自動で取り直す（requests が必要）
            creds = user_credentials.Credentials.from_authorized_user_file(g["oauth_token"], SCOPES)
            self.account = "OAuth（個人の Google アカウント）"
        else:
            creds = service_account.Credentials.from_service_account_file(g["credentials"], scopes=SCOPES)
            self.account = creds.service_account_email
        self.svc = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
        self.site = g["site_url"]
        self.search_type = g["search_type"]
        self.row_limit = int(g["row_limit"])
        self.interval = float(g["request_interval_sec"])

    def sites(self) -> list[dict]:
        return self.svc.sites().list().execute(num_retries=NUM_RETRIES).get("siteEntry", [])

    def query(self, start: str, end: str, dimensions: list[str]) -> list[dict]:
        """ページングしながら全行を返す。"""
        rows: list[dict] = []
        start_row = 0
        while True:
            body = {
                "startDate": start, "endDate": end, "dimensions": dimensions,
                "type": self.search_type, "dataState": "final",
                "rowLimit": self.row_limit, "startRow": start_row,
            }
            resp = self.svc.searchanalytics().query(siteUrl=self.site, body=body).execute(num_retries=NUM_RETRIES)
            time.sleep(self.interval)
            batch = resp.get("rows", [])
            rows.extend(batch)
            if len(batch) < self.row_limit:
                return rows
            start_row += self.row_limit


def metrics(r: dict) -> tuple:
    return (int(r["clicks"]), int(r["impressions"]), float(r["ctr"]), float(r["position"]))


def fetch_date(gsc: Gsc, conn, d: str) -> int:
    """1日分を取り直して、その日の行を置き換える。返り値は保存した行数。"""
    site = gsc.query(d, d, ["device"])
    pages = gsc.query(d, d, ["page", "device"])
    detail = gsc.query(d, d, ["query", "page", "device"])
    with conn:  # 1日分を1トランザクションで置き換える（途中で落ちても半端に残らない）
        for t in ("site_daily", "page_daily", "query_page_daily"):
            conn.execute(f"DELETE FROM {t} WHERE date = ?", (d,))
        conn.executemany("INSERT INTO site_daily VALUES (?,?,?,?,?,?)",
                         [(d, r["keys"][0], *metrics(r)) for r in site])
        conn.executemany("INSERT INTO page_daily VALUES (?,?,?,?,?,?,?)",
                         [(d, *r["keys"], *metrics(r)) for r in pages])
        conn.executemany("INSERT INTO query_page_daily VALUES (?,?,?,?,?,?,?,?)",
                         [(d, *r["keys"], *metrics(r)) for r in detail])
    return len(site) + len(pages) + len(detail)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    gsc = Gsc(cfg)

    if args.check:
        log(f"account: {gsc.account}")
        sites = gsc.sites()
        log(f"見えるプロパティ: {[(s['siteUrl'], s['permissionLevel']) for s in sites]}")
        if not any(s["siteUrl"] == gsc.site for s in sites):
            die(f"{gsc.site} への権限がありません（GSC のユーザーに追加されているか確認）")
        log("OK")
        return

    today_pt = datetime.now(GSC_TZ).date()
    if args.start or args.end:
        start = date.fromisoformat(args.start or args.end)
        end = date.fromisoformat(args.end or args.start)
    else:
        months = int(cfg["gsc"]["history_months"])
        start = today_pt - timedelta(days=months * 30)  # 16ヶ月 ≒ 480日。端は GSC が持っていなければ空で返る
        end = today_pt - timedelta(days=1)

    conn = connect_db(cfg)
    run_id = conn.execute(
        "INSERT INTO fetch_runs (started_at, range_start, range_end, status) VALUES (?,?,?,?)",
        (datetime.now(JST).isoformat(timespec="seconds"), str(start), str(end), "running"),
    ).lastrowid
    conn.commit()

    try:
        final_dates = sorted({r["keys"][0] for r in gsc.query(str(start), str(end), ["date"])})
        stored = {row[0] for row in conn.execute("SELECT DISTINCT date FROM site_daily")}
        recheck_from = str(end - timedelta(days=int(cfg["gsc"]["recheck_days"]) - 1))
        if args.start or args.end:
            targets = final_dates  # 期間指定時は全部取り直す
        else:
            targets = [d for d in final_dates if d not in stored or d >= recheck_from]
        log(f"確定済み {len(final_dates)}日（{final_dates[0] if final_dates else '-'}〜"
            f"{final_dates[-1] if final_dates else '-'}）、取得対象 {len(targets)}日")

        total = 0
        for i, d in enumerate(targets, 1):
            n = fetch_date(gsc, conn, d)
            total += n
            if i % 20 == 0 or i == len(targets):
                log(f"  {i}/{len(targets)} {d} 累計 {total}行")

        conn.execute("UPDATE fetch_runs SET finished_at=?, dates_fetched=?, rows_fetched=?, status='ok' WHERE id=?",
                     (datetime.now(JST).isoformat(timespec="seconds"), len(targets), total, run_id))
        conn.commit()
        log(f"完了 {len(targets)}日 {total}行")
    except HttpError as e:
        msg = f"GSC API エラー {e.status_code}: {e.reason}"
        conn.execute("UPDATE fetch_runs SET finished_at=?, status='error', message=? WHERE id=?",
                     (datetime.now(JST).isoformat(timespec="seconds"), msg, run_id))
        conn.commit()
        die(msg)


if __name__ == "__main__":
    main()
