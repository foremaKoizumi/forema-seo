"""未開拓キーワードの提案の記録（history.csv。GitHub に置く）。1行 = 1つの語 × 1回の提案。"""
from __future__ import annotations

import csv
import json
import re
import unicodedata
from pathlib import Path

import tasks as T
from common import resolve

FIELDS = ["period", "no", "proposed_date", "term", "variants", "verdict", "impressions", "clicks", "position",
          "voices", "score", "measure", "action", "reason", "target_url", "product_ids", "products",
          "status", "decided_at", "task_id", "done_date", "verified_date", "effect", "slack_ts", "handled_reply_ts"]
PROPOSED, SPARE, ADOPTED, SKIPPED, DONE = "提案", "予備", "採用", "見送り", "実施"
MEASURES = {"product": "商品名・商品ページの改善", "collection": "コレクションページ",
            "article_add": "既存記事への追記", "article_new": "新規記事"}
# tasks.csv の種類（どれも提案のみ。Shopify は自動で変更しない）
TASK_KIND = {"product": "product", "collection": "product", "article_add": "body", "article_new": "other"}
SPECIES = {"犬": ["犬", "いぬ", "わんこ", "わんちゃん", "ドッグ"], "猫": ["猫", "ねこ", "にゃんこ", "キャット"]}


def norm(s: str) -> str:
    """照合用: 全角半角・大文字小文字・ひらがなとカタカナの違いをそろえる。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def key(term: str) -> frozenset[str]:
    """語順の違いを無視した語の同一判定。"""
    return frozenset(norm(term).split())


def groups(term: str, variants: dict) -> list[list[str]]:
    """検索語を [[単語1とその表記ゆれ], [単語2…]] にする。"""
    out = []
    for w in term.split():
        alts = {norm(w)} | {norm(x) for x in SPECIES.get(w, [])}
        alts |= {norm(v) for v in (variants.get(w) or []) if len(norm(v)) >= 2}
        out.append(sorted(alts))
    return out


def judge(gsc_rows: list[tuple], grp: list[list[str]], min_impr: int, buried: float) -> dict:
    """全単語（表記ゆれ含む）を含むクエリを合計して判定する。gsc_rows = [(正規化した語, クリック, 表示, 順位)]。"""
    hit = [r for r in gsc_rows if all(any(a in r[0] for a in g) for g in grp)]
    clicks, impr = sum(r[1] for r in hit), sum(r[2] for r in hit)
    pos = sum(r[3] * r[2] for r in hit) / impr if impr else None
    if impr < min_impr:
        v = "圏外"
    elif clicks == 0 and pos >= buried:
        v = "埋もれ"
    else:
        v = "対象外"
    return {"verdict": v, "impressions": impr, "clicks": clicks, "position": pos, "queries": len(hit)}


def path_of(cfg: dict) -> Path:
    return resolve(cfg["paths"]["history"])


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


def variants_of(row: dict) -> dict:
    return json.loads(row["variants"] or "{}")


def sync_from_tasks(rows: list[dict], tasks: list[dict]) -> bool:
    """tasks.csv で「実施済み」「見送り」になったものを写す（人が更新するのは tasks.csv だけでよい）。"""
    by_id, changed = {t["id"]: t for t in tasks}, False
    for r in rows:
        t = by_id.get(r["task_id"])
        if not t or r["status"] not in (ADOPTED, DONE):
            continue
        if t["status"] == T.STATUS_DONE and re.fullmatch(r"\d{4}-\d\d-\d\d", t["done_date"]):
            new = (DONE, t["done_date"])
        elif t["status"] == T.STATUS_SKIPPED:
            new = (SKIPPED, "")
        else:
            continue
        if new != (r["status"], r["done_date"]):
            r["status"], r["done_date"], changed = *new, True
    return changed
