"""未開拓キーワード発掘（毎月1日と15日の 7:23）。

  1. お客様の言葉を集める（レビュー、権限があればサイト内検索）。投稿者名・メール・電話番号はここで落とす
  2. Claude が検索語の候補を作る（道具なし）
  3. GSC の直近90日の全クエリと照合し、圏外／埋もれ／対象外をプログラムで判定する
  4. Claude が最大10語に絞る。合計点と順番はプログラムが決める
  5. Slack に投稿し、history.csv に記録する。番号の返信は keywords_reply.py が受ける

  python app/keywords.py                       # 本番（cron から）。同じ回（1日の回・15日の回）は二度送らない
  python app/keywords.py --test-output work/keywords_test.md   # 投稿も記録もせず、結果をファイルに出す
  python app/keywords.py --check "犬 ふりかけ" "猫 水分補給"      # GSC の判定だけ（Claude を使わない）
"""
from __future__ import annotations

import argparse
import json
import math
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus

import kw_history as H
import tasks as T
from checks import claim_warnings, notation_problems
from common import JST, connect_db, load_config, log, resolve, s2d, shift
from fetch_gsc import Gsc
from shopify import Shopify
from weekly import call_claude, extract_json

EMAIL = re.compile(r"[\w.+-]+[@＠][\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"(?<!\d)0\d{1,4}[-ー－ ]?\d{1,4}[-ー－ ]?\d{3,4}(?!\d)")


# ---------------------------------------------------------------- 1. お客様の言葉

def redact(text: str, name: str = "") -> str:
    if len(name) >= 2:
        text = text.replace(name, "〇〇")
    text = PHONE.sub("〇〇", EMAIL.sub("〇〇", text))
    return re.sub(r"\s+", " ", text).strip()


def collect_reviews(shop: Shopify) -> tuple[list[dict], dict[str, dict]]:
    """（レビュー, {handle: 商品}）。投稿者名は本文から消すためだけに使い、返り値に含めない。"""
    reviews, products = {}, {}
    for p in shop.products_with_reviews():
        if p["onlineStoreUrl"]:
            products[p["handle"]] = {"id": str(p["legacyResourceId"]), "title": p["title"], "seo_title": p["seo"]["title"] or ""}
        for r in json.loads(p["reviews"]["value"]) if p["reviews"] else []:
            if not r.get("is_publish"):
                continue
            name = (r.get("author_name") or "").strip()
            reviews.setdefault(str(r["id"]), {
                "id": str(r["id"]), "product": p["title"], "rating": r.get("rating"),
                "posted_at": r.get("posted_at") or "",
                "text": redact(f"{r.get('title') or ''} {r.get('body') or ''}", name)})
    if not reviews:
        raise RuntimeError("レビューを1件も取得できませんでした（メタフィールド poingpong.reviews）")
    return list(reviews.values()), products


def pick_reviews(reviews: list[dict], used: dict[str, str], n_old: int) -> list[dict]:
    """初回は全件。2回目以降は新着＋過去分 n_old 件（最後に使ってから長いものから）。"""
    if not used:
        return reviews
    new = [r for r in reviews if r["id"] not in used]
    old = sorted((r for r in reviews if r["id"] in used), key=lambda r: (used[r["id"]], int(r["id"])))
    return new + old[:n_old]


def site_searches(shop: Shopify) -> tuple[list[tuple[str, int]], str]:
    """（[(語, 回数)], 通知に載せる注記）。取れなくても全体は止めない。"""
    try:
        rows = shop.shopifyql("FROM searches SHOW searches GROUP BY search_query SINCE -90d UNTIL today "
                              "ORDER BY searches DESC LIMIT 1000")
    except Exception as e:  # noqa: BLE001
        log(f"サイト内検索の取得に失敗: {e}")
        return [], "サイト内検索は取得に失敗したため、レビューだけで作成"
    if rows is None:
        return [], "サイト内検索は権限がなく使えないため、レビューだけで作成"
    out = [(q, int(r["searches"])) for r in rows
           if (q := (r.get("search_query") or "").strip()) and len(q) <= 40 and redact(q) == re.sub(r"\s+", " ", q)]
    return out, ""


# ---------------------------------------------------------------- 2. 候補

def chunks(reviews: list[dict], size: int) -> list[str]:
    lines, out, cur, n, last = [], [], [], 0, None
    for r in sorted(reviews, key=lambda r: r["product"]):
        lines.append((r["product"], f"- ★{r['rating']} {r['posted_at']} {r['text']}"))
    for product, line in lines:
        if n + len(line) > size and cur:
            out.append("\n".join(cur))
            cur, n, last = [], 0, None
        if product != last:
            cur.append(f"## {product}")
            last = product
        cur.append(line)
        n += len(line)
    if cur:
        out.append("\n".join(cur))
    return out


def clean_candidate(c: dict, products: dict) -> dict | None:
    term = re.sub(r"\s+", " ", str(c.get("term") or "")).strip()
    if not 2 <= len(term.split()) <= 4 or len(term) > 40 or EMAIL.search(term) or PHONE.search(term):
        return None
    variants = c.get("variants") if isinstance(c.get("variants"), dict) else {}
    variants = {w: [str(x) for x in v][:6] for w, v in variants.items() if w in term.split() and isinstance(v, list)}
    return {"term": term, "type": "read" if c.get("type") == "read" else "product", "variants": variants,
            "voice_words": [str(w) for w in c.get("voice_words") or [] if len(str(w)) >= 2][:6],
            "handles": [h for h in c.get("handles") or [] if h in products][:4]}


def trim_reads(cands: list[dict], share: float) -> list[dict]:
    """読むだけの語が全体の share を超えないように、後ろから落とす。"""
    n_product = sum(c["type"] == "product" for c in cands)
    allow, out = math.floor(n_product * share / (1 - share) + 1e-9), []
    for c in cands:
        if c["type"] == "read":
            if allow <= 0:
                continue
            allow -= 1
        out.append(c)
    return out


def make_candidates(cfg: dict, reviews: list[dict], searches: list, products: dict, skip: list[str]) -> list[dict]:
    k = cfg["keywords"]
    head = resolve("prompts/kw_candidates.md").read_text(encoding="utf-8")
    plist = "\n".join(f"- {h}: {p['title']}" for h, p in products.items())
    parts = chunks(reviews, int(k["chunk_chars"]))
    want = math.ceil((int(k["candidates_min"]) + int(k["candidates_max"])) / 2 / len(parts))
    cands, seen = [], {H.key(t) for t in skip}

    def ask(part: str, n: int) -> None:
        done = skip + [c["term"] for c in cands]
        prompt = (f"{head}\n\n# 今回作る数\n{n}語\n\n# すでに出した語\n" + ("、".join(done) or "なし")
                  + f"\n\n# 販売中の商品（handle: 商品名）\n{plist}\n\n# お客様の声（レビュー）\n{part}")
        if searches:
            prompt += "\n\n# お客様の声（サイト内検索: 語 回数）\n" + "\n".join(f"- {q} {c}" for q, c in searches)
        for attempt in (1, 2):
            try:
                got = extract_json(call_claude(cfg, prompt))["candidates"]
                break
            except (ValueError, KeyError) as e:
                log(f"候補の JSON を読めません（{attempt}回目）: {type(e).__name__}")
                if attempt == 2:
                    raise RuntimeError("検索語の候補を Claude から受け取れませんでした（JSON 不正）") from None
        for c in got:
            c = clean_candidate(c, products)
            if c and H.key(c["term"]) not in seen:
                seen.add(H.key(c["term"]))
                cands.append(c)

    for part in parts:
        ask(part, want)
    share = float(k["read_share_max"])
    if len(trim_reads(cands, share)) < int(k["candidates_min"]):  # 足りなければ1回だけ追加
        ask(parts[0], int(k["candidates_min"]) - len(trim_reads(cands, share)) + 8)
    out = trim_reads(cands[: int(k["candidates_max"])], share)
    log(f"候補 {len(out)}語（読むだけの語 {sum(c['type'] == 'read' for c in out)}）")
    return out


def count_voices(cands: list[dict], reviews: list[dict], searches: list) -> None:
    """根拠の声の件数をプログラムで数える（全レビュー対象。片方の動物だけの話は、もう片方の語に数えない）。"""
    texts = [H.norm(r["text"]) for r in reviews]
    has = {s: [any(H.norm(w) in t for w in ws) for t in texts] for s, ws in H.SPECIES.items()}
    limit = len(texts) * 0.15
    for c in cands:
        words = [w for w in map(H.norm, c["voice_words"]) if w and sum(w in t for t in texts) <= limit]
        species = [s for s in H.SPECIES if s in c["term"].split()]
        other = [s for s in H.SPECIES if s not in species] if len(species) == 1 else []
        n = 0
        for i, t in enumerate(texts):
            if any(w in t for w in words) and not (other and has[other[0]][i] and not has[species[0]][i]):
                n += 1
        grp = H.groups(c["term"], c["variants"])
        content = [g for g, w in zip(grp, c["term"].split()) if w not in H.SPECIES]
        c["search_count"] = sum(n_ for q, n_ in searches if content and all(any(a in H.norm(q) for a in g) for g in content))
        c["voices"] = n + c["search_count"]


# ---------------------------------------------------------------- 3. GSC で引き算

def gsc_rows(gsc: Gsc, start: str, end: str) -> list[tuple]:
    rows = gsc.query(start, end, ["query"])
    log(f"GSC {start}〜{end}: {len(rows)}クエリ")
    return [(H.norm(r["keys"][0]), int(r["clicks"]), int(r["impressions"]), float(r["position"])) for r in rows]


# ---------------------------------------------------------------- 4. 絞り込み

def voice_score(n: int) -> int:
    return 3 if n >= 30 else 2 if n >= 10 else 1 if n >= 3 else 0


def select(cfg: dict, cands: list[dict], products: dict, shop: Shopify) -> list[dict]:
    if not cands:
        return []
    k = cfg["keywords"]
    ids = {f"K{i:02d}": c for i, c in enumerate(cands, 1)}
    def with_seo(title: str, seo: str | None) -> str:
        return f"{title}（SEOタイトル: {seo or '未設定'}）"

    pages = {f"/products/{h}": with_seo(p["title"], p["seo_title"]) for h, p in products.items()}
    cols = {f"/collections/{c['handle']}": with_seo(c["title"], c["seo"]["title"])
            for c in shop.collections() if not c["title"].startswith("__")}
    arts = {a["url"]: a["title"] for a in shop.article_titles()}
    allowed = {"product": pages, "collection": cols, "article_add": arts, "article_new": {}}

    def listing(d: dict) -> str:
        return "\n".join(f"- {u} {t}" for u, t in d.items())

    prompt = (resolve("prompts/kw_select.md").read_text(encoding="utf-8") + "\n\n# 候補（ID 語／判定／お客様の声の件数／つながる商品）\n"
              + "\n".join(f"- {i} {c['term']}／{c['verdict']}／{c['voices']}件／{'、'.join(c['handles'])}" for i, c in ids.items())
              + f"\n\n# 商品\n{listing(pages)}\n\n# コレクション\n{listing(cols)}\n\n# 公開中の記事\n{listing(arts)}\n")
    out, problems = [], []
    for attempt in (1, 2):
        extra = "\n\n# 前回の出力の問題（直して出力し直すこと）\n" + "\n".join(f"- {p}" for p in problems) if problems else ""
        problems, out, used = [], [], set()
        try:
            sel = extract_json(call_claude(cfg, prompt + extra))["selected"]
        except (ValueError, KeyError) as e:
            problems = [f"JSON として読めません: {type(e).__name__}"]
            log(f"絞り込み（{attempt}回目）: {problems[0]}")
            continue
        for s in sel[: int(k["max_count"])]:
            c, m, url = ids.get(s.get("id")), s.get("measure"), s.get("target_url") or ""
            handles = [h for h in s.get("handles") or [] if h in products][:4] or (c or {}).get("handles", [])
            action, reason = redact(str(s.get("action") or "")), redact(str(s.get("reason") or ""))
            bad = []
            if not c or s.get("id") in used:
                bad.append("ID が候補に無いか重複")
            if m not in H.MEASURES:
                bad.append("measure が不正")
            elif (url and url not in allowed[m]) or (not url and m in ("product", "article_add")):
                bad.append(f"target_url が一覧に無い: {url or '（空）'}")
            if not handles:
                bad.append("つながる商品が無い")
            bad += notation_problems([action, reason]) + claim_warnings([action, reason])
            if bad:
                problems.append(f"{s.get('id')}: " + "、".join(bad))
                continue
            used.add(s["id"])
            pts = [min(3, max(0, int(s.get(x) or 0))) for x in ("purchase", "fit", "edge")]
            out.append({**c, "measure": m, "target_url": url, "handles": handles, "action": action, "reason": reason,
                        "score": sum(pts) + voice_score(c["voices"])})
        log(f"絞り込み（{attempt}回目）: {len(out)}語" + (f"、問題 {len(problems)}件: {'；'.join(problems)}" if problems else ""))
        if not problems:
            break
    if not out and problems:
        raise RuntimeError("絞り込みの結果が検査に通りませんでした: " + "；".join(problems)[:500])
    order = list(H.MEASURES)
    return sorted(out, key=lambda c: (-c["score"], order.index(c["measure"]), -c["voices"]))


# ---------------------------------------------------------------- 7. 90日後の検証

def verify_due(cfg: dict, hist: list[dict], gsc: Gsc, shop: Shopify, last: str) -> list[tuple[dict, str]]:
    k, out = cfg["keywords"], []
    days = int(k["verify_days"])
    for r in hist:
        if r["status"] != H.DONE or r["verified_date"] or not r["done_date"] or shift(r["done_date"], days) > last:
            continue
        spans = [(shift(r["done_date"], -days), shift(r["done_date"], -1)), (shift(r["done_date"], 1), shift(r["done_date"], days))]
        grp = H.groups(r["term"], H.variants_of(r))
        b, a = (H.judge(gsc_rows(gsc, *s), grp, int(k["min_impressions"]), float(k["buried_position"])) for s in spans)
        ids = [i for i in r["product_ids"].split() if i.isdigit()]
        money = None
        if ids:
            sales = [shop.shopifyql("FROM sales SHOW net_sales WHERE subscription_or_one_time = 'one_time' "
                                    f"GROUP BY product_id SINCE {s} UNTIL {e} ORDER BY net_sales DESC LIMIT 1000") for s, e in spans]
            if None not in sales:
                money = [sum(float(x["net_sales"] or 0) for x in rows if str(x["product_id"]) in ids) for rows in sales]
        out.append((r, f"表示 {b['impressions']}→{a['impressions']}、順位 {T.fmt_pos(b['position'])}→{T.fmt_pos(a['position'])}、"
                       f"クリック {b['clicks']}→{a['clicks']}、対象商品の売上（定期便を除く） "
                       + (f"{money[0]:,.0f}円→{money[1]:,.0f}円" if money else "権限がなく未取得")))
    return out


# ---------------------------------------------------------------- 5. 投稿

def message(now: datetime, sel: list[dict], hints: list[dict], notes: list[str], effects: list, products: dict, main_count: int) -> str:
    half = "前半" if now.day < 15 else "後半"
    L = [f":mag_right: *未開拓キーワード（{now.month}月{half}）*"]
    if not sel:
        L.append("今回は、条件に合う新しい語がありませんでした。")
    for i, c in enumerate(sel, 1):
        if i == main_count + 1:
            L.append("\n*予備*")
        state = "GSC上は圏外" if c["verdict"] == "圏外" else \
            f"埋もれ（表示{c['impressions']}・クリック0・{c['position']:.0f}位）"
        voice = f"お客様の声{c['voices']}件"
        url = "https://www.google.com/search?q=" + quote_plus(c["term"])
        names = products[c["handles"][0]]["title"] + (" ほか" if len(c["handles"]) > 1 else "")
        target = f" <https://fore-ma.com{c['target_url']}|対象ページ>" if c["target_url"] else "（新しく作る）"
        L.append(f"{i}. *{c['term']}* ｜ {state} ｜ {voice}")
        if i <= main_count:
            L += [f"   商品：{names}", f"   施策：{H.MEASURES[c['measure']]}{target} — {c['action']}",
                  f"   理由：{c['reason']}", f"   <{url}|検索結果を見る>"]
        else:
            L.append(f"   施策：{H.MEASURES[c['measure']]} — {c['action']}　<{url}|検索結果を見る>")
    if sel:
        L += ["\n▼ キーワードプランナーに貼り付け（検索数の確認用。目安は月100以上）", ",".join(c["term"] for c in sel),
              "\n採用する番号を、この投稿のスレッドに返信してください（例: `1,3`）。見送りは `見送り 2`、すべて見送りは :x:"]
    if hints:
        L.append("\n:bulb: 商品開発のヒント（つながる商品が無い語）：" + "、".join(f"{h['term']}（声{h['voices']}件）" for h in hints))
    if effects:
        L.append("\n:bar_chart: *実施から90日の結果*（前後90日の比較）")
        L += [f"• 「{r['term']}」（{r['done_date']} 実施）: {t}" for r, t in effects]
    if notes:
        L.append("\n" + "\n".join(f":information_source: {n}" for n in notes))
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-output", metavar="FILE")
    ap.add_argument("--check", nargs="+", metavar="TERM")
    args = ap.parse_args()
    cfg = load_config()
    k = cfg["keywords"]
    now = datetime.now(JST)
    today, period = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-") + ("1" if now.day < 15 else "2")
    test = bool(args.test_output or args.check)
    hpath, tpath, spath = H.path_of(cfg), resolve(cfg["paths"]["tasks"]), resolve(cfg["paths"]["kw_state"])

    if not test:
        T.git_pull()
    hist = H.load(hpath)
    state = json.loads(spath.read_text(encoding="utf-8")) if spath.exists() else {"posted": {}, "used": {}}
    if not test and (period in state["posted"] or any(r["period"] == period for r in hist)):
        log(f"{period} の回は送信済みのため、何もしません")
        return
    H.sync_from_tasks(hist, T.load(tpath))

    last = connect_db(cfg).execute("SELECT MAX(date) FROM fetched_days").fetchone()[0]
    gsc = Gsc(cfg)
    rows = gsc_rows(gsc, shift(last, -(int(k["window_days"]) - 1)), last)

    def judged(term: str, variants: dict) -> dict:
        return H.judge(rows, H.groups(term, variants), int(k["min_impressions"]), float(k["buried_position"]))

    if args.check:
        for t in args.check:
            v = judged(t, {})
            print(f"{t}: {v['verdict']}（表示 {v['impressions']}、クリック {v['clicks']}、順位 {T.fmt_pos(v['position'])}、該当 {v['queries']}クエリ）")
        return

    shop = Shopify(cfg)
    reviews, products = collect_reviews(shop)
    picked = pick_reviews(reviews, state["used"], int(k["old_reviews"]))
    searches, note = site_searches(shop)
    log(f"レビュー {len(reviews)}件中 {len(picked)}件、サイト内検索 {len(searches)}語を使用")

    skip = [r["term"] for r in hist if r["status"] in (H.ADOPTED, H.DONE)
            or (r["status"] in (H.PROPOSED, H.SKIPPED)
                and (s2d(today) - s2d((r["decided_at"] or r["proposed_date"])[:10])).days < int(k["skip_days"]))]
    cands = make_candidates(cfg, picked, searches, products, skip)
    count_voices(cands, reviews, searches)
    cands = [c for c in cands if c["voices"] > 0]  # 根拠を数えられない語は使わない
    for c in cands:
        c.update(judged(c["term"], c["variants"]))
    tally = {v: sum(c["verdict"] == v for c in cands) for v in ("圏外", "埋もれ", "対象外")}
    log(f"判定: {tally}")
    openc = [c for c in cands if c["verdict"] != "対象外"]
    hints = sorted((c for c in openc if not c["handles"]), key=lambda c: -c["voices"])[:5]
    sel = select(cfg, [c for c in openc if c["handles"]], products, shop)
    effects = verify_due(cfg, hist, gsc, shop, last)
    text = message(now, sel, hints, [note] if note else [], effects, products, int(k["main_count"]))
    if EMAIL.search(text) or PHONE.search(text):
        raise RuntimeError("投稿文にメールアドレスか電話番号らしき文字列があるため、送信を中止しました")

    work = resolve(cfg["paths"]["work"])
    work.mkdir(exist_ok=True)
    detail = json.dumps({"period": period, "tally": tally, "candidates": cands, "selected": sel}, ensure_ascii=False, indent=2)
    if args.test_output:
        out = Path(args.test_output)
        table = "\n".join(f"| {c['term']} | {c['type']} | {c['verdict']} | {c['impressions']} | {c['clicks']} | "
                          f"{T.fmt_pos(c['position'])} | {c['voices']} | {'、'.join(c['handles']) or '—'} |" for c in cands)
        out.write_text(f"{text}\n\n---\n\n## 全候補（{len(cands)}語、{tally}）\n\n| 語 | 種類 | 判定 | 表示 | クリック | 順位 | 声 | 商品 |\n"
                       f"|---|---|---|---|---|---|---|---|\n{table}\n", encoding="utf-8")
        out.with_suffix(".json").write_text(detail, encoding="utf-8")
        log(f"試験の結果を {out} に書きました（Slack・記録は変更なし）")
        return

    from slackbot import SlackBot
    ts = SlackBot(cfg).post(text)
    # 投稿できたら、まず「送信済み」を残す（この後で失敗しても二重に送らない）
    state["posted"][period] = ts
    state["used"].update({r["id"]: period for r in picked})
    tmp = spath.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(spath)
    for i, c in enumerate(sel, 1):
        hist.append({**{f: "" for f in H.FIELDS}, "period": period, "no": str(i), "proposed_date": today, "term": c["term"],
                     "variants": json.dumps(c["variants"], ensure_ascii=False), "verdict": c["verdict"],
                     "impressions": c["impressions"], "clicks": c["clicks"],
                     "position": "" if c["position"] is None else f"{c['position']:.1f}", "voices": c["voices"],
                     "score": c["score"], "measure": c["measure"], "action": c["action"], "reason": c["reason"],
                     "target_url": c["target_url"], "product_ids": " ".join(products[h]["id"] for h in c["handles"]),
                     "products": "／".join(products[h]["title"] for h in c["handles"]),
                     "status": H.PROPOSED if i <= int(k["main_count"]) else H.SPARE, "slack_ts": ts})
    for r, t in effects:
        r["verified_date"], r["effect"] = today, t
    H.save(hpath, hist)
    (work / f"keywords_{period}.json").write_text(detail, encoding="utf-8")
    log(f"history.csv に {len(sel)}語を記録")
    T.git_sync(hpath, f"未開拓キーワード {period}（{len(sel)}語）")


if __name__ == "__main__":
    main()
