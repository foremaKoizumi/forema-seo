"""承認制の下書き作成と、原因調査の報告。

  種類 title       … 記事タイトル・SEO タイトル・SEO 説明文の変更案を作り、Slack に「承認待ち」として投稿する
                     （反映は approve.py が ✅ を見てから行う。このファイルは Shopify に書き込まない）
  種類 investigate … GSC と Shopify の情報から原因を調べ、Slack に報告する（ページは変えない）

  python app/draft.py                 # 今日の週次で出たタスク（cron の週次から）
  python app/draft.py T007 T010       # 指定したタスク（直近更新の記事も対象にするなら --force）
  python app/draft.py T007 --dry-run  # 投稿・記録をせずに表示
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import changes as C
import tasks as T
from checks import claim_warnings, notation_problems, numbers, unknown_numbers
from common import JST, connect_db, load_config, log, normpage, pct, resolve, shift
from kw_history import norm
from shopify import FIELD_LABEL, Shopify, body_text, headings
from slackbot import SlackBot
from weekly import call_claude, extract_json, f_ctr, f_pos

# ---------------------------------------------------------------- GSC の材料

class Material:
    """ID 付きの表を作る（Claude にはこの文だけを渡し、数値はここから引用させる）。"""

    def __init__(self, conn, cfg: dict):
        self.conn, self.cfg = conn, cfg
        self.n = int(cfg["weekly"]["window_days"])
        self.last = conn.execute("SELECT MAX(date) FROM site_daily").fetchone()[0]
        self.C = (shift(self.last, -(self.n - 1)), self.last)
        self.P = (shift(self.last, -(2 * self.n - 1)), shift(self.last, -self.n))
        self.ids: set[str] = set()
        self.parts: list[str] = []

    def q(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def table(self, header, rows, prefix=None) -> str:
        out = ["| " + " | ".join((["ID"] if prefix else []) + header) + " |",
               "|" + "---|" * (len(header) + (1 if prefix else 0))]
        for k, r in enumerate(rows, 1):
            cells = [str(x) for x in r]
            if prefix:
                self.ids.add(f"{prefix}{k}")
                cells = [f"{prefix}{k}"] + cells
            out.append("| " + " | ".join(cells) + " |")
        return "\n".join(out)

    def page_queries(self, page: str, limit: int = 20) -> None:
        rows = self.q("""
            SELECT query,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) pw,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) ppw
            FROM query_page_daily WHERE date BETWEEN ? AND ? AND normpage(page) = ?
            GROUP BY query HAVING i + pi > 0 ORDER BY i + pi DESC LIMIT ?""",
                      (*self.C, *self.C, *self.C, *self.P, *self.P, *self.P, self.P[0], self.C[1], page, limit))
        self.parts.append(
            f"## P: このページに表示された検索語（直近{self.n}日 {self.C[0]}〜{self.C[1]} と、前の{self.n}日 {self.P[0]}〜{self.P[1]}）\n"
            + self.table(["検索語", "クリック", "表示回数", "CTR", "平均順位", "前クリック", "前表示", "前平均順位"],
                         [[qq, c, i, f_ctr(c, i), f_pos(pw, i), pc, pi, f_pos(ppw, pi)]
                          for qq, c, i, pw, pc, pi, ppw in rows], "P"))

    def page_total(self, page: str) -> None:
        rows = []
        for name, w in (("直近", self.C), ("前の期間", self.P)):
            c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM page_daily "
                              "WHERE date BETWEEN ? AND ? AND normpage(page) = ?", (*w, page))[0]
            ac, ai = self.q("SELECT SUM(clicks), SUM(impressions) FROM ai_page_daily "
                            "WHERE date BETWEEN ? AND ? AND normpage(page) = ?", (*w, page))[0]
            rows.append([f"{name}{self.n}日", f"{w[0]}〜{w[1]}", int(c or 0), int(i or 0), f_ctr(c or 0, i or 0),
                         f_pos(pw, i), int(ac or 0), int(ai or 0)])
        self.parts.append("## このページの合計（検索語が分かる分のみ。AI = AI による概要・AI モード経由）\n" + self.table(
            ["期間", "日付", "クリック", "表示回数", "CTR", "平均順位", "AIクリック", "AI表示"], rows, "G"))

    def weekly_trend(self, page: str = "", query: str = "", weeks: int = 12) -> None:
        rows = []
        for k in range(weeks - 1, -1, -1):
            e = shift(self.last, -7 * k)
            s = shift(e, -6)
            if query:
                sql = ("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM query_page_daily "
                       "WHERE date BETWEEN ? AND ? AND query = ?" + (" AND normpage(page) = ?" if page else ""))
                c, i, pw = self.q(sql, (s, e, query, page) if page else (s, e, query))[0]
            elif page:
                c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM page_daily "
                                  "WHERE date BETWEEN ? AND ? AND normpage(page) = ?", (s, e, page))[0]
            else:
                c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM site_daily "
                                  "WHERE date BETWEEN ? AND ?", (s, e))[0]
            rows.append([f"{s}〜{e}", int(c or 0), int(i or 0), f_ctr(c or 0, i or 0), f_pos(pw, i)])
        label = (f"検索語「{query}」" if query else "") + (f"ページ {page}" if page else "") or "サイト全体"
        prefix = "WQ" if query else ("WP" if page else "WS")
        self.parts.append(f"## 週ごとの推移: {label}（直近{weeks}週）\n"
                          + self.table(["週", "クリック", "表示回数", "CTR", "平均順位"], rows, prefix))

    def daily(self, page: str = "", query: str = "", days: int = 14) -> None:
        """直近 days 日の日別。1日だけの変動か、続いている変化かを見分けるため。"""
        s = shift(self.last, -(days - 1))
        if query:
            sql = ("SELECT date, SUM(clicks), SUM(impressions), SUM(position*impressions) FROM query_page_daily "
                   "WHERE date BETWEEN ? AND ? AND query = ?" + (" AND normpage(page) = ?" if page else "") + " GROUP BY date")
            got = {d: (c, i, pw) for d, c, i, pw in self.q(sql, (s, self.last, query, page) if page else (s, self.last, query))}
        else:
            got = {d: (c, i, pw) for d, c, i, pw in self.q(
                "SELECT date, SUM(clicks), SUM(impressions), SUM(position*impressions) FROM page_daily "
                "WHERE date BETWEEN ? AND ? AND normpage(page) = ? GROUP BY date", (s, self.last, page))}
        rows = []
        for k in range(days):
            d = shift(s, k)
            c, i, pw = got.get(d, (0, 0, None))
            rows.append([d, int(c or 0), int(i or 0), f_pos(pw, i)])
        label = f"検索語「{query}」" if query else f"ページ {page}"
        prefix = "DQ" if query else "DP"
        self.parts.append(f"## 日別の推移: {label}（直近{days}日。1日だけの変動か、続いている変化かを見る）\n"
                          + self.table(["日付", "クリック", "表示回数", "平均順位"], rows, prefix))

    def query_pages(self, query: str, limit: int = 10) -> None:
        rows = self.q("""
            SELECT normpage(page) p,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) pw,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) ppw
            FROM query_page_daily WHERE date BETWEEN ? AND ? AND query = ?
            GROUP BY p ORDER BY i + pi DESC LIMIT ?""",
                      (*self.C, *self.C, *self.C, *self.P, *self.P, *self.P, self.P[0], self.C[1], query, limit))
        self.parts.append(f"## 検索語「{query}」で表示された自サイトのページ（直近{self.n}日と前の{self.n}日）\n"
                          + self.table(["ページ", "クリック", "表示回数", "平均順位", "前クリック", "前表示", "前平均順位"],
                                       [[p, c, i, f_pos(pw, i), pc, pi, f_pos(ppw, pi)]
                                        for p, c, i, pw, pc, pi, ppw in rows], "QP"))

    def site_total(self) -> None:
        rows = []
        for name, w in (("直近", self.C), ("前の期間", self.P)):
            c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM site_daily "
                              "WHERE date BETWEEN ? AND ?", w)[0]
            rows.append([f"{name}{self.n}日", int(c or 0), int(i or 0), f_ctr(c or 0, i or 0), f_pos(pw, i)])
        c1, c0 = rows[0][1], rows[1][1]
        self.parts.append("## サイト全体（匿名化分も含む正しい合計）\n" + self.table(
            ["期間", "クリック", "表示回数", "CTR", "平均順位"], rows, "S") + f"\n- クリック 前の期間比 {pct(c1, c0)}")

    def text(self) -> str:
        return "\n\n".join(self.parts)


def task_block(t: dict) -> str:
    return (f"# タスク {t['id']}（{t['proposed_date']} の週次で提案）\n- 題名: {t['title']}\n- 対象ページ: {t['target_page'] or '-'}"
            f"\n- 検索語: {t['target_query'] or '-'}\n- 根拠: {t['evidence']}\n- 作業: {t['action']}")


def page_kind(url: str) -> str:
    return {"products": "商品", "collections": "コレクション"}.get(url.split("/")[1], "記事")


def title_label(url: str) -> str:
    return {"商品": "商品名", "コレクション": "コレクション名"}.get(page_kind(url), FIELD_LABEL["title"])


def article_block(a: dict) -> str:
    hs = headings(a["body"])
    label = title_label(a["url"])
    return (f"# {page_kind(a['url'])}の現在の状態（Shopify）\n"
            f"- URL: {a['url']}\n- {label}: {a['title']}\n- SEO タイトル: {a['seo_title'] or f'（未設定。{label}が使われる）'}\n"
            f"- SEO 説明文: {a['seo_description'] or '（未設定）'}\n- 最終更新: {a['updated_at']}\n"
            "- 見出し:\n" + ("\n".join(f"  - {h}" for h in hs) or "  （なし）")
            + f"\n- 本文の冒頭: {body_text(a['body'], 1200)}")


# ---------------------------------------------------------------- 下書き（title）

def check_draft(d: dict, art: dict, ids: set[str], known: set[str]) -> tuple[list[str], list[str]]:
    """(直させる問題, 警告)。"""
    problems, warns = [], []
    for f in ("title", "seo_title", "seo_description", "reason"):
        if not str(d.get(f, "")).strip():
            problems.append(f"{f} が空です")
    if problems:
        return problems, warns
    if all(d[f].strip() == (art[f] or "").strip() for f in ("title", "seo_title", "seo_description")):
        problems.append("3項目とも現在の値と同じです（変更案になっていません）")
    bad = [i for i in d.get("evidence_ids", []) if i not in ids]
    if bad:
        problems.append(f"材料に無い ID {bad}")
    for f in ("title", "seo_title", "seo_description", "reason"):
        u = unknown_numbers(d[f], known)
        if u:
            problems.append(f"{f}: 材料に無い数値 {u}")
    problems += notation_problems([d["title"], d["seo_title"], d["seo_description"], d["reason"]])
    warns += claim_warnings([d["title"], d["seo_title"], d["seo_description"]])
    if any(b in d["seo_title"].lower() for b in ("forema", "フォレマ")):
        problems.append("SEO タイトルにブランド名があります（テーマが末尾に「 – Forema - フォレマ」を付けるので二重になる）")
    if not 25 <= len(d["seo_title"]) <= 40:
        warns.append(f"SEO タイトルが {len(d['seo_title'])}字（目安 25〜40字）")
    if not 70 <= len(d["seo_description"]) <= 120:
        warns.append(f"SEO 説明文が {len(d['seo_description'])}字（目安 70〜120字）")
    if d["title"].strip() != art["title"].strip():
        warns.append("記事タイトル（ページの見出し）も変わります")
    return problems, warns


def make_draft(cfg: dict, conn, task: dict, art: dict, feedback: str = "", previous: dict | None = None
               ) -> tuple[dict, list[str]]:
    m = Material(conn, cfg)
    m.page_total(art["url"])
    m.page_queries(art["url"])
    is_article = page_kind(art["url"]) == "記事"
    prompt = (resolve("prompts/draft_title.md" if is_article else "prompts/draft_shop.md").read_text(encoding="utf-8") + "\n\n" + task_block(task) + "\n\n"
              + article_block(art) + "\n\n# 材料（GSC 確定データ）\n" + m.text())
    if previous:
        prompt += ("\n\n# 前回の案（担当者が作り直しを求めた）\n" + json.dumps(previous, ensure_ascii=False, indent=1)
                   + f"\n\n# 担当者の指示（最優先で反映する）\n{feedback}")
    known = numbers(prompt) | numbers(body_text(art["body"], 100000))
    problems: list[str] = []
    for attempt in (1, 2):
        text = call_claude(cfg, prompt if attempt == 1 else
                           prompt + "\n\n# 前回の出力の問題（直して出力し直すこと）\n" + "\n".join(f"- {p}" for p in problems))
        try:
            d = extract_json(text)
        except (ValueError, json.JSONDecodeError) as e:
            problems, d = [f"JSON として読めません: {e}"], None
            continue
        d = {k: (v.strip() if isinstance(v, str) else v) for k, v in d.items()}
        if not is_article:
            d["title"] = art["title"]  # 商品名・コレクション名は変えない
        problems, warns = check_draft(d, art, m.ids, known)
        if not is_article:
            missing = [w for w in task["target_query"].split() if norm(w) not in norm(d.get("seo_title") or "")]
            if missing:
                warns.append(f"SEO タイトルに検索語の「{'」「'.join(missing)}」が入っていません")
        log(f"下書きの検査（{attempt}回目）: " + ("合格" if not problems else "；".join(problems)))
        if not problems:
            return d, warns
    if d is None:
        raise RuntimeError("下書きを JSON として読めませんでした")
    return d, problems + warns


def draft_text(row: dict, task: dict, warns: list[str], expires: str, redo: bool = False) -> str:
    def show(v: str) -> str:
        return v if v else "（未設定）"
    out = [f":memo: *【承認待ち】{task['id']} {task['title']}*（{row['change_id']}{'・作り直し' if redo else ''}）",
           f"対象: <https://fore-ma.com{row['url']}|{row['url']}>"]
    for f in C.SEO_FIELDS:
        b, a = row[f"{f}_before"], row[f"{f}_after"]
        label = title_label(row["url"]) if f == "title" else FIELD_LABEL[f]
        if a == b:
            out.append(f"*{label}*（変更なし）: {show(b)}")
        else:
            out += [f"*{label}*", f"　前: {show(b)}", f"　後: {a}（{len(a)}字）"]
    out.append(f"理由: {row['reason']}")
    if warns:
        out.append(":warning: " + "；".join(warns))
    out.append(f"✅ 反映 ／ ❌ 見送り ／ このスレッドに返信で作り直し ／ {expires} で期限切れ")
    return "\n".join(out)


def new_change_row(rows: list[dict], task: dict, art: dict, d: dict, warns: list[str]) -> dict:
    row = {k: "" for k in C.FIELDS}
    row.update(change_id=C.next_id(rows), task_id=task["id"], article_id=art["id"], url=art["url"], status=C.PENDING,
               reason=d["reason"] + (f"（{', '.join(d['evidence_ids'])}）" if d.get("evidence_ids")
                                     and not all(i in d["reason"] for i in d["evidence_ids"]) else ""),
               warnings="；".join(warns), posted_at=C.now())
    for f in C.SEO_FIELDS:
        row[f"{f}_before"] = art[f] or ""
        row[f"{f}_after"] = d[f]
    return row


def expires_label(cfg: dict) -> str:
    return (datetime.now(JST) + timedelta(days=int(cfg["approval"]["expire_days"]))).strftime("%-m/%-d %H:%M")


def recently_updated(cfg: dict, art: dict) -> bool:
    upd = datetime.strptime(art["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - upd < timedelta(days=int(cfg["approval"]["recent_update_days"]))


def do_title(cfg, conn, shop, bot, task, crow, force, dry_run) -> str:
    """戻り値は結果の短い説明（ログ・まとめ用）。"""
    art = shop.item_by_path(task["target_page"])
    if not art:
        return f"{task['id']}: {task['target_page']} が Shopify に見つかりません（下書きなし）"
    if any(r["article_id"] == art["id"] and r["status"] == C.PENDING for r in crow):
        return f"{task['id']}: 同じページに承認待ちの下書きがあります（下書きなし）"
    # 商品の更新日時は在庫の増減でも動くため、記事だけで見る
    if page_kind(art["url"]) == "記事" and recently_updated(cfg, art) and not force:
        return (f"{task['id']}: 記事が {art['updated_at'][:10]} に更新済み（直近{cfg['approval']['recent_update_days']}日以内）"
                "のため、効果を待って下書きしません")
    d, warns = make_draft(cfg, conn, task, art)
    row = new_change_row(crow, task, art, d, warns)
    text = draft_text(row, task, warns, expires_label(cfg))
    if dry_run:
        print("----- 下書き（dry-run）-----\n" + text)
        return f"{task['id']}: 下書きを表示（dry-run）"
    ts = bot.post(text)
    row["slack_ts"] = row["slack_thread_ts"] = ts
    crow.append(row)
    return f"{task['id']}: 下書き {row['change_id']} を投稿"


# ---------------------------------------------------------------- 調査（investigate）

def check_report(d: dict, ids: set[str], known: set[str]) -> list[str]:
    problems = []
    if not str(d.get("summary", "")).strip():
        problems.append("summary が空です")
    for f, mx in (("findings", 5), ("likely_causes", 3), ("next_steps", 3)):
        if len(d.get(f, [])) > mx:
            problems.append(f"{f} が {len(d[f])} 件あります（最大{mx}件）")
    texts = [str(d.get("summary", ""))] + [str(x) for x in d.get("findings", [])] + \
            [str(x) for x in d.get("likely_causes", [])] + [str((x or {}).get("action", "")) for x in d.get("next_steps", [])]
    for s in texts:
        u = unknown_numbers(s, known)
        if u:
            problems.append(f"材料に無い数値 {u}: {s[:40]}…")
    bad = [i for i in d.get("evidence_ids", []) if i not in ids]
    if bad:
        problems.append(f"材料に無い ID {bad}")
    return problems + notation_problems(texts)


ARTICLE_RE = r"/blogs/[^/]+/[^/]+/?"


def live_meta(path: str) -> dict | None:
    """公開ページの <title> と meta description（読むだけ）。取れなければ None。"""
    import html
    import re
    from urllib.parse import quote

    import requests
    try:
        r = requests.get("https://fore-ma.com" + quote(path, safe="/"), timeout=20,
                         headers={"User-Agent": "Mozilla/5.0 (compatible; forema-seo)"})
        if r.status_code != 200:
            log(f"公開ページの取得に失敗（続行）: HTTP {r.status_code} {path}")
            return None
        t = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
        d = re.search(r'<meta\s+name="description"\s+content="([^"]*)"', r.text, re.I)
        clean = (lambda x: html.unescape(re.sub(r"\s+", " ", x)).strip())
        return {"title": clean(t.group(1)) if t else "（なし）", "description": clean(d.group(1)) if d else "（なし）"}
    except requests.RequestException as e:
        log(f"公開ページの取得に失敗（続行）: {e}")
        return None


def title_steps(d: dict) -> list[dict]:
    """調査報告の次の手のうち、ブログ記事のタイトル・説明文の変更（自動で下書きにつなげるもの）。最大1件。"""
    import re
    out = []
    for x in d.get("next_steps", []) or []:
        page = normpage((x or {}).get("target_page") or "") or ""
        if (x or {}).get("kind") == "title" and re.fullmatch(ARTICLE_RE, page):
            out.append({**x, "target_page": page.rstrip("/")})
    return out[:1]


def followup_task(trows: list[dict], task: dict, d: dict, step: dict) -> dict:
    """調査の結果から、タイトル変更のタスクを作る（tasks.csv に追加する行）。"""
    tid = T.next_ids(trows, 1)[0]
    same_page = step["target_page"] == normpage(task["target_page"] or "")
    return {**{k: "" for k in T.FIELDS}, "id": tid, "proposed_date": datetime.now(JST).strftime("%Y-%m-%d"),
            "title": f"{task['id']} の調査から: 記事のタイトル・説明文を改善", "area": task["area"], "kind": "title",
            "target_page": step["target_page"], "target_query": task["target_query"] if same_page else "",
            "evidence": f"{task['id']} の調査報告: {d.get('summary', '')}"[:500],
            "action": step.get("action", ""), "expected_effect": f"{task['id']} の調査報告にもとづく改善",
            "status": T.STATUS_PROPOSED, "note": f"{task['id']} の調査から自動で追加"}


def do_investigate(cfg, conn, shop, bot, task, trows, crow, dry_run) -> list[str]:
    m = Material(conn, cfg)
    page, query = task["target_page"], task["target_query"]
    m.site_total()
    m.weekly_trend()
    if page:
        m.page_total(page)
        m.weekly_trend(page=page)
        m.daily(page=page)
        m.page_queries(page, 15)
    if query:
        m.weekly_trend(query=query)
        m.daily(query=query)
        m.query_pages(query)
    info = None
    if page:
        try:
            info = shop.page_info(page)
        except Exception as e:  # noqa: BLE001
            log(f"Shopify のページ情報を取得できませんでした（続行）: {e}")
    info_txt = ("# ページの現在の状態（Shopify）\n" + "\n".join(
        f"- {k}: " + ("\n" + "\n".join(f"  - {h}" for h in v) if isinstance(v, list) else str(v))
        for k, v in info.items())) if info else "# ページの現在の状態（Shopify）\n- 取得なし（記事・商品・コレクション以外、または見つからない）"
    if page:
        live = live_meta(page)
        info_txt += ("\n\n# 公開ページの実際の表示（いま fore-ma.com が返している HTML）\n"
                     + (f"- title: {live['title']}\n- meta description: {live['description']}" if live
                        else "- 取得できませんでした"))
    prompt = (resolve("prompts/investigate.md").read_text(encoding="utf-8") + "\n\n" + task_block(task) + "\n\n"
              + info_txt + "\n\n# 材料（GSC 確定データ。日付は米国太平洋時間）\n" + m.text())
    known = numbers(prompt)
    problems: list[str] = []
    d = None
    for attempt in (1, 2):
        text = call_claude(cfg, prompt if attempt == 1 else
                           prompt + "\n\n# 前回の出力の問題（直して出力し直すこと）\n" + "\n".join(f"- {p}" for p in problems))
        try:
            d = extract_json(text)
        except (ValueError, json.JSONDecodeError) as e:
            problems, d = [f"JSON として読めません: {e}"], None
            continue
        problems = check_report(d, m.ids, known)
        log(f"調査報告の検査（{attempt}回目）: " + ("合格" if not problems else "；".join(problems)))
        if not problems:
            break
    if d is None:
        raise RuntimeError("調査報告を JSON として読めませんでした")
    stamp = datetime.now(JST).strftime("%Y-%m-%d")
    work = resolve(cfg["paths"]["work"])
    (work / f"investigate_{task['id']}_{stamp}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    out = [f":mag: *【調査報告】{task['id']} {task['title']}*",
           "対象: " + " ／ ".join(x for x in (f"`{page}`" if page else "", f"検索語「{query}」" if query else "") if x),
           f"> {d['summary']}", "*分かったこと*"] + [f"• {x}" for x in d.get("findings", [])]
    if d.get("likely_causes"):
        out += ["*考えられる原因*"] + [f"• {x}" for x in d["likely_causes"]]
    steps = title_steps(d)
    if d.get("next_steps"):
        out += ["*次の手*"]
        for x in d["next_steps"]:
            auto = steps and x.get("action") == steps[0].get("action")
            out.append(f"• {x.get('action', '')}" + ("（→ 改善案の下書きを続けて投稿します）" if auto else ""))
    if problems:
        out.append(":warning: 自動検査で解消しなかった点（数値は元データで確認してください）: " + "；".join(problems))
    out.append("_ページは変更していません。記事のタイトル・説明文の変更は改善案として続けて投稿します（✅ で反映）。"
               "それ以外の次の手を進める場合は Claude に伝えてください。_")
    text = "\n".join(out)
    results = []
    if dry_run:
        print("----- 調査報告（dry-run）-----\n" + text)
        results.append(f"{task['id']}: 調査報告を表示（dry-run）")
    else:
        bot.post(text)
        task["note"] = (task["note"] + f" 調査報告 {stamp}").strip()
        results.append(f"{task['id']}: 調査報告を投稿")
    # 記事のタイトル・説明文を変えるべきと分かったら、タスクを作って改善案（下書き）まで続ける
    for step in steps:
        nt = followup_task(trows, task, d, step)
        if not dry_run:
            trows.append(nt)
        results.append(f"{task['id']} → {nt['id']} を追加（{nt['target_page']}）")
        results.append(do_title(cfg, conn, shop, bot, nt, crow, False, dry_run))
    return results


# ---------------------------------------------------------------- 入口

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("task_ids", nargs="*")
    ap.add_argument("--force", action="store_true", help="直近に更新された記事も下書きする")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    if not cfg["approval"].get("enabled", False) and not args.dry_run:
        log("承認制の自動実行は無効です（config.toml の [approval] enabled）")
        return
    conn = connect_db(cfg)
    tpath, cpath = resolve(cfg["paths"]["tasks"]), C.path_of(cfg)
    if not args.dry_run:
        T.git_pull()
    trows, crow = T.load(tpath), C.load(cpath)
    today = datetime.now(JST).strftime("%Y-%m-%d")
    if args.task_ids:
        targets = [t for t in trows if t["id"] in args.task_ids]
        missing = set(args.task_ids) - {t["id"] for t in targets}
        if missing:
            raise SystemExit(f"tasks.csv に無い ID: {sorted(missing)}")
    else:
        targets = [t for t in trows if t["proposed_date"] == today and t["status"] == T.STATUS_PROPOSED
                   and t["kind"] in ("title", "investigate")]
    if not targets:
        log("下書き・調査の対象はありません")
        return
    shop = Shopify(cfg)
    bot = None if args.dry_run else SlackBot(cfg)
    results = []
    for t in targets:
        # 未開拓キーワードの商品・コレクションは、ID を指定した時だけ作り直せる（通常は keywords_reply.py が作る）
        shop_seo = args.task_ids and t["area"] == "未開拓キーワード" and t["target_page"].startswith(("/products/", "/collections/"))
        if t["kind"] == "title" or shop_seo:
            if not args.task_ids and any(r["task_id"] == t["id"] for r in crow):
                continue
            results.append(do_title(cfg, conn, shop, bot, t, crow, args.force, args.dry_run))
        elif t["kind"] == "investigate":
            if not args.task_ids and "調査報告" in t["note"]:
                continue
            results.extend(do_investigate(cfg, conn, shop, bot, t, trows, crow, args.dry_run))
        else:
            results.append(f"{t['id']}: 種類が「{t['kind'] or '未設定'}」のため対象外（title か investigate のみ）")
        log(results[-1])
    if args.dry_run:
        return
    skipped = [r for r in results if "下書きしません" in r or "下書きなし" in r or "対象外" in r]
    if skipped:
        bot.post(":information_source: 下書きを作らなかったタスク\n" + "\n".join(f"• {s}" for s in skipped))
    C.save(cpath, crow)
    T.save(tpath, trows)
    T.git_sync([cpath, tpath], f"下書き・調査 {today}（{', '.join(t['id'] for t in targets)}）")


if __name__ == "__main__":
    main()
