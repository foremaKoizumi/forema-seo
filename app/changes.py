"""承認制の変更記録（changes.csv。GitHub に置き、誰でも履歴を追えるようにする）。

1行 = 1つの下書き。作り直すと古い行は「作り直し」になり、新しい行ができる。

  python app/changes.py list            # 一覧
  python app/changes.py revert C001     # 反映済みの変更を元に戻す（今の値が「後」と一致する時だけ）
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
from pathlib import Path

from common import JST, load_config, log, resolve

FIELDS = ["change_id", "task_id", "article_id", "url", "status",
          "title_before", "title_after", "seo_title_before", "seo_title_after",
          "seo_description_before", "seo_description_after",
          "reason", "warnings", "posted_at", "decided_at", "applied_at",
          "slack_thread_ts", "slack_ts", "handled_reply_ts", "note"]
PENDING, APPLIED, SKIPPED, EXPIRED, CONFLICT, REVERTED, SUPERSEDED, FAILED = (
    "承認待ち", "反映済み", "見送り", "期限切れ", "競合", "取り消し済み", "作り直し", "失敗")
SEO_FIELDS = ("title", "seo_title", "seo_description")


def path_of(cfg: dict) -> Path:
    return resolve(cfg["paths"]["changes"])


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [{k: (r.get(k) or "") for k in FIELDS} for r in csv.DictReader(f)]


def save(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def next_id(rows: list[dict]) -> str:
    nums = [int(r["change_id"][1:]) for r in rows if r["change_id"][1:].isdigit()]
    return f"C{max(nums, default=0) + 1:03d}"


def now() -> str:
    return datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z")


def parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")


def before(row: dict) -> dict:
    return {f: row[f"{f}_before"] for f in SEO_FIELDS}


def after(row: dict) -> dict:
    return {f: row[f"{f}_after"] for f in SEO_FIELDS}


def changed_fields(row: dict) -> dict:
    """「後」が「前」と違う項目だけ {項目: 後の値}。"""
    return {f: row[f"{f}_after"] for f in SEO_FIELDS if row[f"{f}_after"] != row[f"{f}_before"]}


def matches(article: dict, values: dict, fields) -> bool:
    return all((article.get(f) or "").strip() == (values.get(f) or "").strip() for f in fields)


def revert(cfg: dict, row: dict, shop) -> str:
    """反映済みの変更を元に戻す。戻せたら空文字、戻せなければ理由。"""
    fields = [f for f in SEO_FIELDS if row[f"{f}_after"] != row[f"{f}_before"]]
    art = shop.article_by_id(row["article_id"])
    if not art:
        return "記事が見つかりません（削除された可能性）"
    if not matches(art, after(row), fields):
        return "反映後に記事が変更されているため、自動では戻しません"
    shop.update_article_seo(row["article_id"], {f: row[f"{f}_before"] for f in fields}, art)
    art2 = shop.article_by_id(row["article_id"])
    if not matches(art2, before(row), fields):
        return "戻した後の値が一致しません（Shopify で確認してください）"
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    r = sub.add_parser("revert")
    r.add_argument("change_id")
    args = ap.parse_args()
    cfg = load_config()
    path = path_of(cfg)
    rows = load(path)
    if args.cmd == "list":
        for x in rows:
            print(f"{x['change_id']} {x['task_id']} {x['status']} {x['url']} 投稿 {x['posted_at']} 反映 {x['applied_at']}")
        return
    import tasks as T
    from shopify import Shopify
    row = next((x for x in rows if x["change_id"] == args.change_id), None)
    if not row:
        raise SystemExit(f"{args.change_id} がありません")
    if row["status"] != APPLIED:
        raise SystemExit(f"{args.change_id} は「{row['status']}」なので戻せません（反映済みのものだけ）")
    err = revert(cfg, row, Shopify(cfg))
    if err:
        raise SystemExit(f"戻せませんでした: {err}")
    row["status"], row["note"] = REVERTED, (row["note"] + f" 手動で取り消し {now()}").strip()
    save(path, rows)
    tpath = resolve(cfg["paths"]["tasks"])
    trows = T.load(tpath)
    for t in trows:
        if t["id"] == row["task_id"]:
            t["status"], t["done_date"] = T.STATUS_SKIPPED, ""
            t["note"] = (t["note"] + f" {row['change_id']} を取り消し").strip()
    T.save(tpath, trows)
    log(f"{args.change_id} を元に戻しました")
    T.git_sync([path, tpath], f"変更 {args.change_id} を取り消し")


if __name__ == "__main__":
    main()
