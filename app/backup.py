"""GSC データの月別バックアップ（GitHub の private リポジトリへ）。

GSC は16ヶ月より古いデータを消すので、貯めた SQLite が唯一の長期記録になる。
確定して取り直しも終わった月（月末から recheck_days + 5 日以上たった月）を、テーブルごとに
backup/gsc/YYYY-MM/<table>.csv.gz に書き出してコミットする。一度書いた月は書き直さない。

  python app/backup.py            # 通常（週次ジョブから）
  python app/backup.py --no-push  # 書き出すだけ
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import subprocess
from datetime import date, timedelta

from common import ROOT, connect_db, load_config, log, resolve, today_gsc

TABLES = ["site_daily", "page_daily", "query_page_daily", "ai_site_daily", "ai_page_daily"]


def month_end(ym: str) -> date:
    y, m = map(int, ym.split("-"))
    return (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    conn = connect_db(cfg)
    base = resolve(cfg["paths"]["backup"])
    settle = int(cfg["gsc"]["recheck_days"]) + 5
    months = [m for (m,) in conn.execute("SELECT DISTINCT substr(date,1,7) FROM site_daily ORDER BY 1")]
    written = []
    for ym in months:
        if month_end(ym) + timedelta(days=settle) > today_gsc():
            continue  # まだ取り直しの可能性がある
        d = base / ym
        if d.exists():
            continue
        d.mkdir(parents=True)
        for t in TABLES:
            cur = conn.execute(f"SELECT * FROM {t} WHERE substr(date,1,7) = ? ORDER BY 1,2,3", (ym,))
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([c[0] for c in cur.description])
            w.writerows(cur)
            # mtime=0 で同じ中身なら同じバイト列になる
            with open(d / f"{t}.csv.gz", "wb") as f, gzip.GzipFile(fileobj=f, mode="wb", mtime=0) as gz:
                gz.write(buf.getvalue().encode("utf-8"))
        written.append(ym)
    log(f"バックアップを書き出し: {', '.join(written)}" if written else "新しく書き出す月はありません")
    if args.no_push:
        return

    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=300)
    rel = str(base.relative_to(ROOT))
    # 前回 push できなかった分も含め、未コミットのバックアップがあればまとめて反映する
    pending = sorted({line[3:].split("/")[2] for line in git("status", "--porcelain", "-uall", "--", rel).stdout.splitlines()
                      if line[3:].count("/") >= 3})
    if pending:
        git("add", "--", rel)
        r = git("commit", "-m", f"GSC データのバックアップ {pending[0]}〜{pending[-1]}")
        if r.returncode != 0:
            raise RuntimeError(f"git commit 失敗: {r.stderr[-300:]}")
    ahead = git("rev-list", "--count", "@{u}..HEAD").stdout.strip()
    if ahead and ahead != "0":
        r = git("pull", "--rebase", "--autostash")
        if r.returncode != 0:
            git("rebase", "--abort")
            raise RuntimeError(f"git pull 失敗: {r.stderr[-300:]}")
        r = git("push")
        if r.returncode != 0:
            raise RuntimeError(f"git push 失敗: {r.stderr[-300:]}")
        log(f"GitHub に反映しました（{', '.join(pending) or '未 push のコミット'}）")


if __name__ == "__main__":
    main()
