"""Google Search Console の検索パフォーマンスを取得して SQLite に保存する。

動き:
  1. 対象期間（保持期間16ヶ月〜昨日）について、サイト全体の日別データを1回で取得する。
     ここに出てきた日 = GSC 上で確定済みの日（dataState=final）とみなす。
  2. 確定済みの日のうち「まだ取得していない日」「生成AIの分が未取得の日」「直近 recheck_days 日」を取得対象にする。
     初回はこれで16ヶ月分のバックフィルになり、2回目以降は差分だけになる。
  3. 対象日ごとに、サイト全体・ページ別・検索語×ページ明細・生成AI（サイト全体・ページ別）を取り直し、
     その日の行を丸ごと置き換える。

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

from common import JST, connect_db, die, load_config, log, today_gsc

SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]  # 読み取り専用
NUM_RETRIES = 5  # 429・5xx・通信エラーは googleapiclient が指数バックオフで再試行する
AI_SCOPE = "generativeAi"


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

    def query(self, start: str, end: str, dimensions: list[str], scope: str | None = None) -> list[dict]:
        """ページングしながら全行を返す。scope="generativeAi" で生成AI経由の分だけになる。"""
        rows: list[dict] = []
        start_row = 0
        while True:
            body = {
                "startDate": start, "endDate": end, "dimensions": dimensions,
                "type": self.search_type, "dataState": "final",
                "rowLimit": self.row_limit, "startRow": start_row,
            }
            if scope:
                body["scope"] = scope
            resp = self.svc.searchanalytics().query(siteUrl=self.site, body=body).execute(num_retries=NUM_RETRIES)
            time.sleep(self.interval)
            batch = resp.get("rows", [])
            rows.extend(batch)
            if len(batch) < self.row_limit:
                return rows
            start_row += self.row_limit


def metrics(r: dict) -> tuple:
    return (int(r["clicks"]), int(r["impressions"]), float(r["ctr"]), float(r["position"]))


def ai_metrics(r: dict) -> tuple:
    return (int(r["clicks"]), int(r["impressions"]), float(r["ctr"]))


def fetch_date(gsc: Gsc, conn, d: str, with_ai: bool) -> int:
    """1日分を取り直して、その日の行を置き換える。返り値は保存した行数。"""
    site = gsc.query(d, d, ["device"])
    pages = gsc.query(d, d, ["page", "device"])
    detail = gsc.query(d, d, ["query", "page", "device"])
    ai_site = gsc.query(d, d, ["device"], AI_SCOPE) if with_ai else []
    ai_pages = gsc.query(d, d, ["page", "device"], AI_SCOPE) if with_ai else []
    now = datetime.now(JST).isoformat(timespec="seconds")
    with conn:  # 1日分を1トランザクションで置き換える（途中で落ちても半端に残らない）
        for t in ("site_daily", "page_daily", "query_page_daily", "ai_site_daily", "ai_page_daily"):
            conn.execute(f"DELETE FROM {t} WHERE date = ?", (d,))
        conn.executemany("INSERT INTO site_daily VALUES (?,?,?,?,?,?)",
                         [(d, r["keys"][0], *metrics(r)) for r in site])
        conn.executemany("INSERT INTO page_daily VALUES (?,?,?,?,?,?,?)",
                         [(d, *r["keys"], *metrics(r)) for r in pages])
        conn.executemany("INSERT INTO query_page_daily VALUES (?,?,?,?,?,?,?,?)",
                         [(d, *r["keys"], *metrics(r)) for r in detail])
        conn.executemany("INSERT INTO ai_site_daily VALUES (?,?,?,?,?)",
                         [(d, r["keys"][0], *ai_metrics(r)) for r in ai_site])
        conn.executemany("INSERT INTO ai_page_daily VALUES (?,?,?,?,?,?)",
                         [(d, *r["keys"], *ai_metrics(r)) for r in ai_pages])
        conn.execute("INSERT OR REPLACE INTO fetched_days VALUES (?,?,?)", (d, now, 1 if with_ai else 0))
    return len(site) + len(pages) + len(detail) + len(ai_site) + len(ai_pages)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    gsc = Gsc(cfg)
    ai_start = cfg["gsc"]["ai_start"]

    if args.check:
        log(f"account: {gsc.account}")
        sites = gsc.sites()
        log(f"見えるプロパティ: {[(s['siteUrl'], s['permissionLevel']) for s in sites]}")
        if not any(s["siteUrl"] == gsc.site for s in sites):
            die(f"{gsc.site} への権限がありません（GSC のユーザーに追加されているか確認）")
        log("OK")
        return

    today_pt = today_gsc()
    if args.start or args.end:
        start = date.fromisoformat(args.start or args.end)
        end = date.fromisoformat(args.end or args.start)
    else:
        months = int(cfg["gsc"]["history_months"])
        start = today_pt - timedelta(days=months * 30)  # 16ヶ月 ≒ 480日。端は GSC が持っていなければ空で返る
        end = today_pt - timedelta(days=1)

    conn = connect_db(cfg)
    # 旧版（fetched_days が無かった頃）に取得した日を、生成AI未取得として登録しておく
    conn.execute("INSERT OR IGNORE INTO fetched_days SELECT DISTINCT date, ?, 0 FROM site_daily",
                 (datetime.now(JST).isoformat(timespec="seconds"),))
    conn.commit()
    run_id = conn.execute(
        "INSERT INTO fetch_runs (started_at, range_start, range_end, status) VALUES (?,?,?,?)",
        (datetime.now(JST).isoformat(timespec="seconds"), str(start), str(end), "running"),
    ).lastrowid
    conn.commit()

    try:
        final_dates = sorted({r["keys"][0] for r in gsc.query(str(start), str(end), ["date"])})
        fetched = dict(conn.execute("SELECT date, ai FROM fetched_days"))
        recheck_from = str(end - timedelta(days=int(cfg["gsc"]["recheck_days"]) - 1))
        if args.start or args.end:
            targets = final_dates  # 期間指定時は全部取り直す
        else:
            targets = [d for d in final_dates
                       if d not in fetched or d >= recheck_from or (d >= ai_start and not fetched[d])]
        log(f"確定済み {len(final_dates)}日（{final_dates[0] if final_dates else '-'}〜"
            f"{final_dates[-1] if final_dates else '-'}）、取得対象 {len(targets)}日")

        total = 0
        for i, d in enumerate(targets, 1):
            total += fetch_date(gsc, conn, d, with_ai=d >= ai_start)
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
