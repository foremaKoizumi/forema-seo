"""週次の改善タスク提案。

  1. GSC データを Python で集計し、ID 付きの表（work/weekly_input_<日付>.md）を作る
  2. prompts/weekly.md と表を `claude -p` に渡す（Claude はファイルにもネットにも触れない: --tools ""）
  3. 返ってきた JSON を検査する（ID が実在するか・数値が表にあるか・表記ルール）。不合格なら1回だけやり直させる
  4. Slack に投稿し、tasks.csv に追記、効果検証の結果も書き込んで GitHub に反映する

  python app/weekly.py              # 通常（cron から）
  python app/weekly.py --dry-run    # 投稿・tasks.csv 更新をせず、文面を表示
  python app/weekly.py --no-claude  # 集計表だけ作る（Claude を呼ばない）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import datetime

from dotenv import dotenv_values

import tasks as T
from checks import notation_problems, numbers, unknown_numbers
from common import (JST, connect_db, deliver, load_config, load_watchlist, log, pct, resolve, shift)

# ---------------------------------------------------------------- 集計

def f_ctr(c: int, i: int) -> str:
    return f"{100 * c / i:.1f}%" if i else "—"


def f_pos(pw, i) -> str:
    return f"{pw / i:.1f}" if i and pw else "—"


class Builder:
    def __init__(self, conn, cfg: dict, wl: dict):
        self.conn, self.cfg, self.wl = conn, cfg, wl
        w = cfg["weekly"]
        self.n = int(w["window_days"])
        self.max_rows = int(w["max_rows"])
        self.last = conn.execute("SELECT MAX(date) FROM site_daily").fetchone()[0]
        self.first = conn.execute("SELECT MIN(date) FROM site_daily").fetchone()[0]
        self.C = (shift(self.last, -(self.n - 1)), self.last)
        self.P = (shift(self.last, -(2 * self.n - 1)), shift(self.last, -self.n))
        y = (shift(self.C[0], -364), shift(self.C[1], -364))  # 52週前（曜日をそろえる）
        self.Y = y if y[0] >= self.first else None
        self.ids: dict[str, str] = {}
        self.parts: list[str] = []
        self.headline: dict = {}

    def q(self, sql: str, params=()) -> list[tuple]:
        return self.conn.execute(sql, params).fetchall()

    def add(self, text: str) -> None:
        self.parts.append(text)

    def table(self, header: list[str], rows: list[list], prefix: str | None = None) -> str:
        out = ["| " + " | ".join((["ID"] if prefix else []) + header) + " |",
               "|" + "---|" * (len(header) + (1 if prefix else 0))]
        for k, r in enumerate(rows, 1):
            cells = [str(x) for x in r]
            if prefix:
                rid = f"{prefix}{k}"
                self.ids[rid] = " / ".join(cells[:2])
                cells = [rid] + cells
            out.append("| " + " | ".join(cells) + " |")
        return "\n".join(out)

    # --- 全体
    def site(self, s: str, e: str) -> tuple[int, int, float]:
        c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM site_daily "
                          "WHERE date BETWEEN ? AND ?", (s, e))[0]
        return int(c or 0), int(i or 0), pw

    def sec_summary(self) -> None:
        rows, vals = [], {}
        for name, w in (("直近", self.C), ("前の期間", self.P), ("前年同期", self.Y)):
            if not w:
                continue
            c, i, pw = self.site(*w)
            vals[name] = (c, i)
            rows.append([f"{name}{self.n}日", f"{w[0]}〜{w[1]}", c, i, f_ctr(c, i), f_pos(pw, i)])
        c, i = vals["直近"]
        dc, = self.q("SELECT SUM(clicks) FROM query_page_daily WHERE date BETWEEN ? AND ?", self.C)[0]
        cover = f"{100 * (dc or 0) / c:.0f}%" if c else "—"
        txt = ["## 全体（サイト合計。匿名化された検索語も含む正しい合計）", self.table(
            ["期間", "日付", "クリック", "表示回数", "CTR", "平均順位"], rows)]
        pc, pi = vals["前の期間"]
        txt.append(f"- クリック 前の期間比 {pct(c, pc)}、表示回数 前の期間比 {pct(i, pi)}")
        if "前年同期" in vals:
            yc, yi = vals["前年同期"]
            txt.append(f"- クリック 前年同期比 {pct(c, yc)}、表示回数 前年同期比 {pct(i, yi)}")
        txt.append(f"- 検索語が分かる割合（直近{self.n}日、明細のクリック ÷ 全体のクリック）: {cover}")
        self.add("\n".join(txt))
        self.headline.update(clicks=c, impr=i, clicks_vs_prev=pct(c, pc), impr_vs_prev=pct(i, pi),
                             clicks_vs_year=pct(c, vals["前年同期"][0]) if "前年同期" in vals else "—",
                             ctr=f_ctr(c, i), cover=cover)

    def sec_weekly(self) -> None:
        rows = []
        for k in range(11, -1, -1):
            e = shift(self.last, -7 * k)
            s = shift(e, -6)
            c, i, pw = self.site(s, e)
            ac, ai = self.q("SELECT SUM(clicks), SUM(impressions) FROM ai_site_daily WHERE date BETWEEN ? AND ?", (s, e))[0]
            rows.append([f"{s}〜{e}", c, i, f_ctr(c, i), f_pos(pw, i),
                         ac if ac is not None else "—", ai if ai is not None else "—"])
        self.add("## 週ごとの推移（直近12週。AI = AI による概要・AI モード経由）\n" + self.table(
            ["週", "クリック", "表示回数", "CTR", "平均順位", "AIクリック", "AI表示"], rows))

    # --- 生成AI
    def sec_ai(self) -> None:
        def tot(w):
            c, i = self.q("SELECT SUM(clicks), SUM(impressions) FROM ai_site_daily WHERE date BETWEEN ? AND ?", w)[0]
            return int(c or 0), int(i or 0)
        c, i = tot(self.C)
        pc, pi = tot(self.P)
        sc, si, _ = self.site(*self.C)
        txt = [f"## A: AI による概要・AI モード経由（{self.cfg['gsc']['ai_start']} 以降のみ。平均順位と検索語は GSC が出さない）",
               f"- 直近{self.n}日: 表示 {i}（全体の {100 * i / si:.0f}%）、クリック {c}（全体の {100 * c / sc:.0f}%）、CTR {f_ctr(c, i)}"
               if si and sc else "- データなし",
               f"- 前の期間: 表示 {pi}、クリック {pc}（クリック 前の期間比 {pct(c, pc)}、表示 前の期間比 {pct(i, pi)}）"]
        rows = self.q("""
            SELECT normpage(page) p,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc
            FROM ai_page_daily WHERE date BETWEEN ? AND ? GROUP BY p HAVING i > 0 ORDER BY i DESC LIMIT ?""",
                      (*self.C, *self.C, *self.P, *self.P, self.P[0], self.C[1], self.max_rows))
        txt.append("AI での表示が多いページ（直近 / 前の期間）:")
        txt.append(self.table(["ページ", "AI表示", "AIクリック", "AI CTR", "前AI表示", "前AIクリック"],
                              [[p, i, c, f_ctr(c, i), pi, pc] for p, i, c, pi, pc in rows], "A"))
        self.add("\n".join(txt))
        self.headline.update(ai_impr=i, ai_clicks=c, ai_impr_share=f"{100 * i / si:.0f}%" if si else "—",
                             ai_click_share=f"{100 * c / sc:.0f}%" if sc else "—", ai_clicks_vs_prev=pct(c, pc))

    # --- あと一歩
    def sec_near(self) -> None:
        w = self.cfg["weekly"]
        rows = self.q("""
            SELECT query, normpage(page) p, SUM(clicks) c, SUM(impressions) i, SUM(position*impressions) pw
            FROM query_page_daily WHERE date BETWEEN ? AND ? GROUP BY query, p
            HAVING i >= ? AND pw / i BETWEEN ? AND ? ORDER BY i DESC LIMIT ?""",
                      (*self.C, w["near_min_impressions"], w["near_pos_min"], w["near_pos_max"], self.max_rows))
        self.add(f"## Q: 平均順位 {w['near_pos_min']:g}〜{w['near_pos_max']:g} 位で表示回数の多い検索語×ページ（直近{self.n}日）\n"
                 + self.table(["検索語", "ページ", "クリック", "表示回数", "CTR", "平均順位"],
                              [[q, p, c, i, f_ctr(c, i), f_pos(pw, i)] for q, p, c, i, pw in rows], "Q"))

    # --- CTR が低いページ
    def sec_lowctr(self) -> None:
        w = self.cfg["weekly"]
        pages = self.q("""SELECT normpage(page) p, SUM(clicks), SUM(impressions), SUM(position*impressions)
                          FROM page_daily WHERE date BETWEEN ? AND ? GROUP BY p""", self.C)
        buckets = [(1, 3), (3, 5), (5, 8), (8, 12), (12, 20), (20, 999)]

        def bucket(pos: float) -> tuple[int, int]:
            return next(b for b in buckets if b[0] <= pos < b[1]) if pos >= 1 else buckets[0]
        tot: dict = {}
        for _, c, i, pw in pages:
            if i:
                b = bucket(pw / i)
                tc, ti = tot.get(b, (0, 0))
                tot[b] = (tc + c, ti + i)
        exp = {b: tc / ti for b, (tc, ti) in tot.items() if ti}
        cand = []
        for p, c, i, pw in pages:
            if i < w["lowctr_min_impressions"]:
                continue
            e = exp.get(bucket(pw / i), 0)
            if e and c / i < 0.6 * e:
                cand.append((round(i * e - c), p, c, i, pw, e))
        cand.sort(reverse=True)
        lines = " / ".join(f"{b[0]}〜{b[1] if b[1] < 999 else ''}位: {100 * exp[b]:.1f}%" for b in buckets if b in exp)
        self.add(f"## L: 表示回数のわりに CTR が低いページ（直近{self.n}日、表示 {w['lowctr_min_impressions']} 以上、"
                 f"同じ順位帯のサイト平均 CTR の6割未満）\n順位帯ごとのサイト平均 CTR: {lines}\n"
                 + self.table(["ページ", "クリック", "表示回数", "CTR", "平均順位", "順位帯の平均CTR", "不足クリック"],
                              [[p, c, i, f_ctr(c, i), f_pos(pw, i), f"{100 * e:.1f}%", short]
                               for short, p, c, i, pw, e in cand[:self.max_rows]], "L"))

    # --- 下落
    def sec_declines(self) -> None:
        rows = self.q("""
            SELECT normpage(page) p,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) pw,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) ppw
            FROM page_daily WHERE date BETWEEN ? AND ? GROUP BY p HAVING pc >= 10 AND c < pc
            ORDER BY (c - pc) ASC LIMIT ?""",
                      (*self.C, *self.P, *self.C, *self.P, *self.C, *self.P, self.P[0], self.C[1], self.max_rows))
        self.add(f"## D: クリックが減ったページ（直近{self.n}日 vs 前の{self.n}日、前の期間 10クリック以上）\n"
                 + self.table(["ページ", "クリック 前→直近", "増減", "表示 前→直近", "平均順位 前→直近", "備考"],
                              [[p, f"{pc}→{c}", pct(c, pc), f"{pi}→{i}", f"{f_pos(ppw, pi)}→{f_pos(pw, i)}",
                                "直近の表示0（URL変更・削除の可能性）" if i == 0 else ""]
                               for p, c, pc, i, pi, pw, ppw in rows], "D"))
        rows = self.q("""
            SELECT query,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) pw,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) ppw
            FROM query_page_daily WHERE date BETWEEN ? AND ? GROUP BY query HAVING pc >= 5 AND c < pc
            ORDER BY (c - pc) ASC LIMIT ?""",
                      (*self.C, *self.P, *self.C, *self.C, *self.P, *self.P, self.P[0], self.C[1], self.max_rows))
        self.add(f"## K: クリックが減った検索語（直近{self.n}日 vs 前の{self.n}日、前の期間 5クリック以上）\n"
                 + self.table(["検索語", "クリック 前→直近", "増減", "表示 前→直近", "平均順位 前→直近"],
                              [[q, f"{pc}→{c}", pct(c, pc), f"{pi}→{i}", f"{f_pos(ppw, pi)}→{f_pos(pw, i)}"]
                               for q, c, pc, i, pw, pi, ppw in rows], "K"))

    # --- サプリ
    def sec_supplement(self) -> None:
        sup = self.wl["supplement"]
        terms = [t.lower() for t in sup.get("query_terms", [])]
        excl = [t.lower() for t in sup.get("query_exclude", [])]
        cond = "(" + " OR ".join(["lower(query) LIKE ?"] * len(terms)) + ")"
        params = [f"%{t}%" for t in terms]
        if excl:
            cond += " AND NOT (" + " OR ".join(["lower(query) LIKE ?"] * len(excl)) + ")"
            params += [f"%{t}%" for t in excl]
        txt = ["## S: サプリ関連の検索語（watchlist.toml の語を含む検索。検索語が分かる分のみ）"]
        rows = []
        vals = {}
        for name, w in (("直近", self.C), ("前の期間", self.P), ("前年同期", self.Y)):
            if not w:
                continue
            c, i, pw = self.q(f"SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM query_page_daily "
                              f"WHERE date BETWEEN ? AND ? AND {cond}", (*w, *params))[0]
            c, i = int(c or 0), int(i or 0)
            vals[name] = (c, i)
            rows.append([f"{name}{self.n}日", c, i, f_ctr(c, i), f_pos(pw, i)])
        txt.append(self.table(["期間", "クリック", "表示回数", "CTR", "平均順位"], rows))
        c, i = vals["直近"]
        pc, pi = vals["前の期間"]
        txt.append(f"- クリック 前の期間比 {pct(c, pc)}、表示回数 前の期間比 {pct(i, pi)}"
                   + (f"、クリック 前年同期比 {pct(c, vals['前年同期'][0])}" if "前年同期" in vals else ""))
        self.headline.update(sup_clicks=c, sup_impr=i, sup_clicks_vs_prev=pct(c, pc), sup_impr_vs_prev=pct(i, pi))
        top = self.q(f"""
            SELECT query,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) c,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) i,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN position*impressions ELSE 0 END) pw,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN clicks ELSE 0 END) pc,
              SUM(CASE WHEN date BETWEEN ? AND ? THEN impressions ELSE 0 END) pi
            FROM query_page_daily WHERE date BETWEEN ? AND ? AND {cond}
            GROUP BY query HAVING i > 0 ORDER BY i DESC LIMIT ?""",
                     (*self.C, *self.C, *self.C, *self.P, *self.P, self.P[0], self.C[1], *params, self.max_rows))
        txt.append("表示回数の多いサプリ関連の検索語（直近）:")
        txt.append(self.table(["検索語", "クリック", "表示回数", "CTR", "平均順位", "前クリック", "前表示"],
                              [[q, c, i, f_ctr(c, i), f_pos(pw, i), pc, pi] for q, c, i, pw, pc, pi in top], "S"))
        self.add("\n".join(txt))

    def sec_watch(self) -> None:
        sup = self.wl["supplement"]
        targets = [f"/products/{h}" for h in sup.get("product_handles", [])] + list(sup.get("pages", []))
        rows, silent = [], []
        for p in targets:
            r = {}
            for name, w in (("c", self.C), ("p", self.P)):
                c, i, pw = self.q("SELECT SUM(clicks), SUM(impressions), SUM(position*impressions) FROM page_daily "
                                  "WHERE date BETWEEN ? AND ? AND normpage(page) = ?", (*w, p))[0]
                r[name] = (int(c or 0), int(i or 0), pw)
            ac, = self.q("SELECT SUM(clicks) FROM ai_page_daily WHERE date BETWEEN ? AND ? AND normpage(page) = ?",
                         (*self.C, p))[0]
            (c, i, pw), (pc, pi, ppw) = r["c"], r["p"]
            if i == 0 and pi == 0:
                silent.append(p)
                continue
            rows.append([p, f"{pc}→{c}", f"{pi}→{i}", f"{f_pos(ppw, pi)}→{f_pos(pw, i)}", int(ac or 0)])
        rows.sort(key=lambda r: -int(r[2].split("→")[1]))
        txt = [f"## W: サプリ関連の商品ページ・記事（watchlist.toml。前の{self.n}日→直近{self.n}日、検索語が分かる分のみ）",
               self.table(["ページ", "クリック 前→直近", "表示 前→直近", "平均順位 前→直近", "AIクリック(直近)"], rows, "W")]
        if silent:
            txt.append("- 両期間とも検索での表示なし: " + "、".join(silent))
        self.add("\n".join(txt))

    # --- 最近更新した記事（Shopify）
    def sec_recent(self, recent: list[dict] | None, days: int) -> None:
        txt = [f"## R: 直近{days}日以内に Shopify で更新された記事（効果が出る前なので、タイトル・説明文の変更を重ねて提案しない）"]
        if recent is None:
            txt.append("- Shopify から取得できませんでした（この週は確認なし）")
        elif not recent:
            txt.append("- なし")
        else:
            txt.append(self.table(["ページ", "記事タイトル", "更新日時(UTC)"],
                                  [[r["url"], r["title"], r["updated_at"]] for r in recent], "R"))
        self.add("\n".join(txt))

    # --- タスク
    def sec_tasks(self, rows: list[dict], verified: dict[str, str]) -> None:
        txt = ["## T: 効果検証（実施日の前後を Python で比較済み）"]
        if verified:
            for tid, eff in verified.items():
                t = next(r for r in rows if r["id"] == tid)
                self.ids[tid] = t["title"]
                txt.append(f"- {tid}「{t['title']}」（実施日 {t['done_date']}）: {eff}")
        else:
            txt.append("- 今週検証するタスクはありません")
        open_rows = [r for r in rows if r["status"] in (T.STATUS_PROPOSED, T.STATUS_DONE)
                     and r["proposed_date"] >= shift(self.last, -120)]
        txt.append("\n## タスクの一覧（未完了・直近、重複提案を避けるため）")
        if open_rows:
            for r in open_rows:
                txt.append(f"- {r['id']}（{r['status']}、{r['proposed_date']}、{r['kind'] or '-'}）{r['title']} / 対象 {r['target_page'] or '-'}"
                           f" / 検索語 {r['target_query'] or '-'}")
        else:
            txt.append("- なし")
        self.add("\n".join(txt))

    def text(self) -> str:
        head = (f"# データ（GSC 確定データ {self.C[0]}〜{self.C[1]}。日付は米国太平洋時間。"
                f"「前の期間」は {self.P[0]}〜{self.P[1]}"
                + (f"、「前年同期」は {self.Y[0]}〜{self.Y[1]}" if self.Y else "") + "）")
        return head + "\n\n" + "\n\n".join(self.parts) + "\n"


# ---------------------------------------------------------------- Claude と検査

def call_claude(cfg: dict, prompt: str) -> str:
    w = cfg["weekly"]
    env = {**os.environ, **{k: v for k, v in dotenv_values(w["claude_env_file"]).items() if v}}
    work = resolve(cfg["paths"]["work"])
    work.mkdir(exist_ok=True)
    cmd = [w["claude_bin"], "-p", "--model", w["model"], "--tools", "", "--output-format", "json"]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=work, env=env, timeout=1200)
    if r.returncode != 0:
        raise RuntimeError(f"claude -p が失敗しました（終了コード {r.returncode}）: {(r.stderr or r.stdout)[-500:]}")
    out = json.loads(r.stdout)
    if out.get("is_error"):
        raise RuntimeError(f"claude -p がエラーを返しました: {str(out.get('result'))[:500]}")
    log(f"claude -p 完了（{out.get('duration_ms', 0) / 1000:.0f}秒、モデル {','.join(out.get('modelUsage', {}).keys())}）")
    return out["result"]


def extract_json(text: str) -> dict:
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    raw = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    return json.loads(raw)


def check(result: dict, ids: dict, source: str) -> list[str]:
    """不合格の理由の一覧（空なら合格）。"""
    problems = []
    tasks = result.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return ["tasks が空、または形式が違います"]
    if len(tasks) > 5:
        problems.append(f"tasks が {len(tasks)} 件あります（最大5件）")
    known = numbers(source)
    for k, t in enumerate(tasks, 1):
        for f in ("title", "evidence", "action", "expected_effect"):
            if not str(t.get(f, "")).strip():
                problems.append(f"タスク{k}: {f} が空です")
        if not (t.get("target_page") or t.get("target_query")):
            problems.append(f"タスク{k}: target_page と target_query の両方が空です")
        if t.get("kind") not in T.KINDS:
            problems.append(f"タスク{k}: kind は {'/'.join(T.KINDS)} のどれか（今は {t.get('kind')!r}）")
        bad = [i for i in t.get("evidence_ids", []) if i not in ids]
        if not t.get("evidence_ids"):
            problems.append(f"タスク{k}: evidence_ids が空です")
        elif bad:
            problems.append(f"タスク{k}: データに無い ID {bad}")
        for f in ("evidence", "expected_effect"):
            unknown = unknown_numbers(str(t.get(f, "")), known)
            if unknown:
                problems.append(f"タスク{k}の{f}: データに無い数値 {unknown}")
    unknown = unknown_numbers(str(result.get("summary", "")), known)
    if unknown:
        problems.append(f"summary: データに無い数値 {unknown}")
    # 表記ルール: 引用（「」“”""``）と決まった言い方を除いて「菌」が残っていたら違反
    texts = [str(result.get("summary", ""))] + [str(t.get(f, "")) for t in tasks
                                                for f in ("title", "evidence", "action", "expected_effect")]
    texts += [str(v) for v in (result.get("verification_comments") or {}).values()]
    problems += notation_problems(texts)
    return problems


# ---------------------------------------------------------------- 出力

def slack_text(b: Builder, result: dict, ids: list[str], verified: dict, rows: list[dict], warnings: list[str]) -> str:
    h = b.headline
    out = [f":bar_chart: *fore-ma.com 週次SEOレポート*（GSC 確定データ {b.C[0]}〜{b.C[1]}・日付は米国太平洋時間）",
           f"*全体*（直近{b.n}日）クリック {h['clicks']}（前の{b.n}日比 {h['clicks_vs_prev']}、前年同期比 {h['clicks_vs_year']}）"
           f"／表示 {h['impr']}（{h['impr_vs_prev']}）／CTR {h['ctr']}",
           f"*AI による概要・AI モード* 表示 {h['ai_impr']}（全体の{h['ai_impr_share']}）／クリック {h['ai_clicks']}"
           f"（全体の{h['ai_click_share']}、前の{b.n}日比 {h['ai_clicks_vs_prev']}）",
           f"*サプリ関連の検索*（検索語が分かる分）クリック {h['sup_clicks']}（{h['sup_clicks_vs_prev']}）"
           f"／表示 {h['sup_impr']}（{h['sup_impr_vs_prev']}）",
           f"> {result.get('summary', '').strip()}", "", ":dart: *今週の改善タスク*"]
    for tid, t in zip(ids, result["tasks"]):
        target = " ／ ".join(x for x in (f"`{t['target_page']}`" if t.get("target_page") else "",
                                         f"検索語「{t['target_query']}」" if t.get("target_query") else "") if x)
        kind = T.normalize_kind(t.get("kind", ""), t.get("target_page", ""))
        out += [f"*{tid}. {t['title']}*（{t.get('area', '')}／{T.KIND_LABEL[kind]}）",
                f"対象: {target}", f"根拠: {t['evidence']}", f"作業: {t['action']}", f"期待効果: {t['expected_effect']}", ""]
    if verified:
        out.append(":mag: *実施済みタスクの効果検証*（実施日の前後{}日を比較）".format(b.cfg["weekly"]["verify_days"]))
        comments = result.get("verification_comments") or {}
        for tid, eff in verified.items():
            t = next(r for r in rows if r["id"] == tid)
            out.append(f"• {tid}「{t['title']}」 {eff}" + (f"\n　→ {comments[tid]}" if comments.get(tid) else ""))
        out.append("")
    out.append("_「タイトル変更・承認制」は続けて下書きを投稿します（✅ で反映）。「調査」は調べた結果を投稿します。"
               "それ以外を実施したら、ID と実施日を Claude に伝えるか GitHub の tasks.csv を更新してください（README 参照）。_")
    if warnings:
        out.append(":warning: 自動検査で解消しなかった点（数値は元データで確認してください）: " + "；".join(warnings))
    return "\n".join(out)


def recent_articles(cfg: dict) -> list[dict] | None:
    """直近 recent_update_days 日に更新された記事。Shopify に繋がらなくても週次は止めない。"""
    from datetime import timedelta, timezone
    try:
        from shopify import Shopify
        since = datetime.now(timezone.utc) - timedelta(days=int(cfg["approval"]["recent_update_days"]))
        return Shopify(cfg).recently_updated_articles(since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    except Exception as e:  # noqa: BLE001
        log(f"Shopify の更新記事を取得できませんでした（続行）: {e}")
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    wl = load_watchlist(cfg)
    conn = connect_db(cfg)
    tasks_path = resolve(cfg["paths"]["tasks"])
    if not args.dry_run:
        T.git_pull()  # 人が GitHub で更新した tasks.csv・watchlist.toml を取り込む
        wl = load_watchlist(cfg)
    rows = T.load(tasks_path)

    b = Builder(conn, cfg, wl)
    verified = {}
    for r in rows:
        if r["status"] == T.STATUS_DONE and r["done_date"] and not r["verified_date"]:
            eff = T.verify(conn, r, int(cfg["weekly"]["verify_days"]), b.last)
            if eff:
                verified[r["id"]] = eff
    b.sec_summary()
    b.sec_weekly()
    b.sec_ai()
    b.sec_near()
    b.sec_lowctr()
    b.sec_declines()
    b.sec_supplement()
    b.sec_watch()
    b.sec_recent(recent_articles(cfg), int(cfg["approval"]["recent_update_days"]))
    b.sec_tasks(rows, verified)
    source = b.text()

    work = resolve(cfg["paths"]["work"])
    work.mkdir(exist_ok=True)
    stamp = datetime.now(JST).strftime("%Y-%m-%d")
    (work / f"weekly_input_{stamp}.md").write_text(source, encoding="utf-8")
    log(f"集計表を作成: work/weekly_input_{stamp}.md（{len(source)}文字、ID {len(b.ids)}件）")
    if args.no_claude:
        print(source)
        return

    prompt = resolve("prompts/weekly.md").read_text(encoding="utf-8") + "\n\n" + source
    result, problems = None, []
    for attempt in (1, 2):
        text = call_claude(cfg, prompt if attempt == 1 else
                           prompt + "\n\n# 前回の出力の問題（直して出力し直すこと）\n" + "\n".join(f"- {p}" for p in problems))
        try:
            result = extract_json(text)
        except (ValueError, json.JSONDecodeError) as e:
            problems = [f"JSON として読めません: {e}"]
            result = None
            continue
        problems = check(result, b.ids, source)
        log(f"検査（{attempt}回目）: " + ("合格" if not problems else "；".join(problems)))
        if not problems:
            break
    if result is None:
        raise RuntimeError("Claude の出力を JSON として読めませんでした: " + "；".join(problems))
    (work / f"weekly_output_{stamp}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    result["tasks"] = result["tasks"][:5]
    new_ids = T.next_ids(rows, len(result["tasks"]))
    msg = slack_text(b, result, new_ids, verified, rows, problems)
    deliver(cfg, msg, args.dry_run)
    if args.dry_run:
        return

    today = datetime.now(JST).strftime("%Y-%m-%d")
    for tid, t in zip(new_ids, result["tasks"]):
        rows.append({**{k: "" for k in T.FIELDS}, "id": tid, "proposed_date": today, "title": t["title"],
                     "area": t.get("area", ""), "kind": T.normalize_kind(t.get("kind", ""), t.get("target_page", "")),
                     "target_page": t.get("target_page", ""),
                     "target_query": t.get("target_query", ""),
                     "evidence": f"{t['evidence']}（{', '.join(t.get('evidence_ids', []))}）",
                     "action": t["action"], "expected_effect": t["expected_effect"], "status": T.STATUS_PROPOSED})
    for r in rows:
        if r["id"] in verified:
            r["verified_date"], r["effect"] = today, verified[r["id"]]
    T.save(tasks_path, rows)
    log(f"tasks.csv に {len(new_ids)}件追加、効果検証 {len(verified)}件")
    T.git_sync(tasks_path, f"週次タスク {today}（{', '.join(new_ids)}）")


if __name__ == "__main__":
    main()
