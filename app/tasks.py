"""改善タスクの履歴（tasks.csv）と効果検証。

tasks.csv は GitHub にも置き、状態（提案／実施済み／見送り）と実施日は人が更新する。
週次ジョブは、実施日から verify_days 日たったタスクについて、実施前後 verify_days 日を比べて effect 欄に書く。
"""
from __future__ import annotations

import csv
import subprocess
from pathlib import Path

from common import ROOT, log, pct, s2d, shift

FIELDS = ["id", "proposed_date", "title", "area", "kind", "target_page", "target_query",
          "evidence", "action", "expected_effect",
          "status", "done_date", "verified_date", "effect", "note"]
STATUS_PROPOSED, STATUS_DONE, STATUS_SKIPPED = "提案", "実施済み", "見送り"
# 種類: title=記事のタイトル・説明文の変更（承認制で自動反映）／investigate=原因調査（報告のみ）
#       body=本文の加筆・見出し・記事間リンク／product=商品・コレクション／other=その他（いずれも提案のみ）
KINDS = ("title", "investigate", "body", "product", "other")
KIND_LABEL = {"title": "タイトル変更・承認制", "investigate": "調査", "body": "本文・提案のみ",
              "product": "商品・提案のみ", "other": "提案のみ"}


def normalize_kind(kind: str, target_page: str) -> str:
    """Claude が付けた種類を、対象 URL と突き合わせて決める（記事以外は title にしない）。"""
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        kind = "other"
    is_article = target_page.startswith("/blogs/") and target_page.count("/") >= 3
    if kind == "title" and not is_article:
        kind = "product" if target_page.startswith(("/products/", "/collections/")) else "other"
    return kind


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [{k: (r.get(k) or "").strip() for k in FIELDS} for r in csv.DictReader(f)]


def save(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def next_ids(rows: list[dict], n: int) -> list[str]:
    nums = [int(r["id"][1:]) for r in rows if r["id"][:1] == "T" and r["id"][1:].isdigit()]
    start = max(nums, default=0) + 1
    return [f"T{i:03d}" for i in range(start, start + n)]


def _agg(conn, sql: str, params: tuple) -> dict:
    c, i, pw = conn.execute(sql, params).fetchone()
    c, i = int(c or 0), int(i or 0)
    return {"clicks": c, "impr": i, "ctr": (c / i if i else 0.0), "pos": (pw / i if i and pw else None)}


def window_stats(conn, start: str, end: str, page: str = "", query: str = "") -> dict:
    """期間の合計。page（正規化済みパス）や query で絞れる。どちらも無ければサイト全体。"""
    if query:
        sql = ("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM query_page_daily "
               "WHERE date BETWEEN ? AND ? AND query = ?" + (" AND normpage(page) = ?" if page else ""))
        return _agg(conn, sql, (start, end, query, page) if page else (start, end, query))
    if page:
        return _agg(conn, "SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM page_daily "
                          "WHERE date BETWEEN ? AND ? AND normpage(page) = ?", (start, end, page))
    return _agg(conn, "SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM site_daily "
                      "WHERE date BETWEEN ? AND ?", (start, end))


def fmt_pos(p) -> str:
    return "—" if p is None else f"{p:.1f}"


def verify(conn, task: dict, days: int, last_date: str) -> str | None:
    """実施日の前後 days 日を比べた結果の文。まだ期間が満ちていなければ None。"""
    done = task["done_date"]
    try:
        s2d(done)
    except ValueError:
        return None
    after = (shift(done, 1), shift(done, days))
    before = (shift(done, -days), shift(done, -1))
    if after[1] > last_date:
        return None
    page, query = task["target_page"], task["target_query"]
    parts = []
    if page:
        b, a = window_stats(conn, *before, page=page), window_stats(conn, *after, page=page)
        parts.append(f"ページ `{page}`: クリック {b['clicks']}→{a['clicks']}（{pct(a['clicks'], b['clicks'])}）、"
                     f"表示 {b['impr']}→{a['impr']}（{pct(a['impr'], b['impr'])}）、"
                     f"平均順位 {fmt_pos(b['pos'])}→{fmt_pos(a['pos'])}")
        main_change = (b, a)
    if query:
        b, a = window_stats(conn, *before, query=query), window_stats(conn, *after, query=query)
        parts.append(f"検索語「{query}」: クリック {b['clicks']}→{a['clicks']}（{pct(a['clicks'], b['clicks'])}）、"
                     f"平均順位 {fmt_pos(b['pos'])}→{fmt_pos(a['pos'])}")
        if not page:
            main_change = (b, a)
    if not parts:
        return None
    sb, sa = window_stats(conn, *before), window_stats(conn, *after)
    rel = ""
    b, a = main_change
    if b["clicks"] and sb["clicks"]:
        diff_pt = ((a["clicks"] / b["clicks"]) - (sa["clicks"] / sb["clicks"])) * 100
        rel = f" → サイト全体の動きを差し引くと {diff_pt:+.0f}pt"
    parts.append(f"同期間のサイト全体 クリック {pct(sa['clicks'], sb['clicks'])}{rel}"
                 f"（比較: {before[0]}〜{before[1]} と {after[0]}〜{after[1]}）")
    return "／".join(parts)


def git_sync(paths: Path | list[Path], message: str) -> bool:
    """tasks.csv などを GitHub に反映する。人が GitHub 上で編集した分は先に取り込む。"""
    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=120)

    paths = paths if isinstance(paths, list) else [paths]
    rels = [str(p.relative_to(ROOT)) for p in paths]
    rel = ", ".join(rels)
    if not git("status", "--porcelain", "--", *rels).stdout.strip():
        return True
    git("add", "--", *rels)
    r = git("commit", "-m", message)
    if r.returncode != 0:
        log(f"git commit 失敗: {r.stderr.strip()[:300]}")
        return False
    r = git("pull", "--rebase", "--autostash")
    if r.returncode != 0:
        git("rebase", "--abort")
        log(f"git pull 失敗（GitHub 側の変更と衝突した可能性）: {r.stderr.strip()[:300]}")
        return False
    r = git("push")
    if r.returncode != 0:
        log(f"git push 失敗: {r.stderr.strip()[:300]}")
        return False
    log(f"GitHub に反映しました: {rel}")
    return True


def git_pull() -> None:
    r = subprocess.run(["git", "pull", "--rebase", "--autostash"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        subprocess.run(["git", "rebase", "--abort"], cwd=ROOT, capture_output=True)
        log(f"git pull 失敗（ローカルのまま続行）: {r.stderr.strip()[:300]}")
