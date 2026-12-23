"""未開拓キーワードの投稿への返信を受ける（cron の poll で10分ごと）。

  スレッドに「1,3」「採用 1 3」 … 採用。tasks.csv にタスクを足し、変更案をスレッドに投稿する
  スレッドに「見送り 2」         … 見送り（12か月は再提案しない）
  投稿に ❌                     … まだ決めていない語をすべて見送り
有効なのは config の approver_id の操作だけ。このファイルは Shopify に書き込まない。

採用した語の対象が今ある商品・コレクションなら、SEO タイトル・説明文の下書きを「承認待ち」として別に投稿する。
反映・作り直し・取り消し・実施日の記録は、記事と同じく approve.py が行う。残り（商品名や本文など）は変更案をスレッドに出す。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta

import changes as C
import kw_history as H
import tasks as T
from checks import claim_warnings, notation_problems
from common import JST, connect_db, load_config, log, resolve, s2d

OPEN = (H.PROPOSED, H.SPARE)


def parse(text: str, valid: set[int]) -> tuple[list[int], list[int]] | None:
    """（採用, 見送り）。番号の指示として読めなければ None（文章の中の数字を番号と取り違えない）。"""
    s = unicodedata.normalize("NFKC", text)
    s = re.sub(r"お願いします|でお願い|にします|します|番|を|は|で|と|[、,・\s。]+", " ", s)
    toks = re.findall(r"採用|見送り|\d+|\S", s)
    adopt, skip, cur, buf = [], [], None, []
    for t in toks:
        if t in ("採用", "見送り"):
            dest = adopt if t == "採用" else skip
            if buf:            # 「1 3 採用」のように番号が先
                dest += buf
                buf, cur = [], None
            else:              # 「採用 1 3」のように番号が後
                cur = dest
        elif t.isdigit() and int(t) in valid:
            (cur if cur is not None else buf).append(int(t))
        else:
            return None
    if buf and (adopt or skip):  # 「1,3 見送り 2」はどちらの番号か決められないので聞き返す
        return None
    adopt += buf
    if not adopt and not skip or set(adopt) & set(skip):
        return None
    return sorted(set(adopt)), sorted(set(skip))


def seo_draft(cfg: dict, bot, row: dict, task: dict) -> tuple[str, str]:
    """SEO の下書きを承認待ちとして投稿する。（下書き ID, 作らなかった理由）。"""
    if row["measure"] not in ("product", "collection") or not row["target_url"]:
        return "", ""
    from draft import draft_text, expires_label, make_draft, new_change_row
    from shopify import Shopify
    if not cfg["approval"].get("enabled", False):
        return "", "承認制の自動反映が無効になっています"
    shop = Shopify(cfg)
    if "write_products" not in shop.scopes():
        return "", "アプリに商品の編集権限（write_products）が無いため、自動で反映できません"
    item = shop.item_by_path(row["target_url"])
    if not item:
        return "", "対象ページが Shopify に見つかりません"
    cpath = C.path_of(cfg)
    crow = C.load(cpath)
    same = [r for r in crow if r["article_id"] == item["id"]]
    if any(r["status"] == C.PENDING for r in same):
        return "", "同じページに承認待ちの下書きがあります"
    wait = timedelta(days=int(cfg["keywords"]["verify_days"]))
    if any(r["status"] == C.APPLIED and r["applied_at"] and datetime.now(JST) - C.parse(r["applied_at"]) < wait for r in same):
        return "", f"同じページを{wait.days}日以内に変更したばかりなので、効果を測り終えるまで重ねて変えません"
    d, warns = make_draft(cfg, connect_db(cfg), task, item)
    new = new_change_row(crow, task, item, d, warns)
    # 番号の返信と作り直しの返信が混ざらないよう、キーワードのスレッドとは別の投稿にする
    new["slack_ts"] = new["slack_thread_ts"] = bot.post(draft_text(new, task, warns, expires_label(cfg)))
    crow.append(new)
    C.save(cpath, crow)
    T.git_sync(cpath, f"下書き {new['change_id']}（{task['id']}）")
    return new["change_id"], ""


def make_plan(cfg: dict, row: dict, drafted: bool) -> str:
    from shopify import Shopify
    from weekly import call_claude
    shop = Shopify(cfg)
    info = shop.page_info(row["target_url"]) if row["target_url"] else None
    src = [f"検索語: {row['term']}", f"施策の区分: {H.MEASURES[row['measure']]}", f"やること: {row['action']}",
           f"理由: {row['reason']}", f"つながる商品: {row['products']}", f"対象ページ: {row['target_url'] or '新しく作る'}"]
    if info:
        src += [f"現在の{a}: {b}" for a, b in info.items()]
    if drafted:
        src.append("SEO タイトルと説明文は別に下書き済み")
    prompt = resolve("prompts/kw_plan.md").read_text(encoding="utf-8") + "\n\n# 材料\n" + "\n".join(src)
    plan = call_claude(cfg, prompt).strip()
    warns = notation_problems([plan]) + claim_warnings([plan])
    return plan + "".join(f"\n:warning: {w}" for w in warns)


def main() -> None:
    cfg = load_config()
    hpath = H.path_of(cfg)
    now = datetime.now(JST)
    since = (now - timedelta(days=int(cfg["keywords"]["reply_days"]))).date()

    def active(rows: list[dict]) -> list[str]:
        return sorted({r["slack_ts"] for r in rows if r["slack_ts"] and r["status"] in OPEN and s2d(r["proposed_date"]) >= since})

    if not active(H.load(hpath)):
        return
    from slackbot import SlackBot
    bot, approver = SlackBot(cfg), cfg["approval"]["approver_id"]
    inbox = {}
    for ts in active(H.load(hpath)):
        done = max(float(r["handled_reply_ts"] or 0) for r in H.load(hpath) if r["slack_ts"] == ts)
        msgs = [m for m in bot.replies(ts) if m.get("user") == approver and not m.get("bot_id")
                and m["ts"] != ts and float(m["ts"]) > done and m.get("text", "").strip()]
        rejected = approver in bot.reactions(ts).get("x", [])
        if msgs or rejected:
            inbox[ts] = (sorted(msgs, key=lambda m: float(m["ts"])), rejected)
    if not inbox:
        return

    T.git_pull()
    tpath = resolve(cfg["paths"]["tasks"])
    hist, trows = H.load(hpath), T.load(tpath)

    def save(msg: str) -> None:
        H.save(hpath, hist)
        T.save(tpath, trows)
        T.git_sync([hpath, tpath], msg)

    for ts, (msgs, rejected) in inbox.items():
        rows = {int(r["no"]): r for r in hist if r["slack_ts"] == ts}
        adopt, skip = [], []
        for m in msgs:
            got = parse(m["text"], set(rows))
            if got is None:
                bot.post(f":grey_question: 番号を読み取れませんでした。`1,3`（採用）か `見送り 2` の形で、1〜{max(rows)} の番号を返信してください",
                         thread_ts=ts)
                continue
            adopt += got[0]
            skip += got[1]
        if rejected:
            skip += [n for n, r in rows.items() if r["status"] in OPEN and n not in adopt]
        for r in rows.values():
            if msgs:
                r["handled_reply_ts"] = msgs[-1]["ts"]
        adopted = []
        for n in dict.fromkeys(skip):
            if rows[n]["status"] in OPEN and n not in adopt:
                rows[n].update(status=H.SKIPPED, decided_at=C.now())
        for n in dict.fromkeys(adopt):
            r = rows[n]
            if r["status"] not in OPEN:
                continue
            tid = T.next_ids(trows, 1)[0]
            trows.append({**{f: "" for f in T.FIELDS}, "id": tid, "proposed_date": now.strftime("%Y-%m-%d"),
                          "title": f"「{r['term']}」の{H.MEASURES[r['measure']]}", "area": "未開拓キーワード",
                          "kind": H.TASK_KIND[r["measure"]], "target_page": r["target_url"], "target_query": r["term"],
                          "evidence": f"GSC の判定: {r['verdict']}、お客様の声 {r['voices']}件", "action": r["action"],
                          "expected_effect": r["reason"], "status": T.STATUS_PROPOSED, "note": f"未開拓キーワード {r['period']} の{n}番"})
            r.update(status=H.ADOPTED, decided_at=C.now(), task_id=tid)
            adopted.append(r)
        # 変更案より先に記録する（案の作成に失敗しても、10分ごとに同じ処理を繰り返さない）
        save(f"未開拓キーワードの返信（採用 {len(adopted)}語）")
        skipped = [str(n) for n in dict.fromkeys(skip) if rows[n]["status"] == H.SKIPPED]
        if skipped:
            bot.post(f":x: 見送りにしました: {', '.join(skipped)}", thread_ts=ts)
        by_id = {t["id"]: t for t in trows}
        for r in adopted:
            tid = r["task_id"]
            try:
                cid, why = seo_draft(cfg, bot, r, by_id[tid])
            except Exception as e:  # noqa: BLE001
                log(f"SEO の下書きに失敗 {tid}: {e}")
                cid, why = "", "SEO の下書きの作成に失敗しました"
            try:
                plan = make_plan(cfg, r, drafted=bool(cid))
            except Exception as e:  # noqa: BLE001
                log(f"変更案の作成に失敗 {tid}: {e}")
                plan = f":warning: 変更案を作れませんでした。「{tid} の変更案を作って」と Claude に伝えてください"
            if cid:
                head = (f":memo: *{tid}「{r['term']}」*\nSEO タイトル・説明文の下書き {cid} をチャンネルに投稿しました。"
                        ":white_check_mark: を付けると反映し、実施日も自動で記録します。\n\n*手で変えるとさらによい部分*（任意。自動では変わりません）")
                tail = ""
            else:
                head = (f":memo: *{tid}「{r['term']}」の変更案*（Shopify は変更していません）"
                        + (f"\n:information_source: {why}" if why else ""))
                tail = f"\n\n実施したら「{tid} を○月○日に実施した」と Claude に伝えるか、tasks.csv を更新してください"
            bot.post(f"{head}\n{plan}{tail}", thread_ts=ts)
        log(f"返信を処理: 採用 {[r['term'] for r in adopted]}、見送り {skipped}")


if __name__ == "__main__":
    main()
