"""未開拓キーワードの投稿への返信を受ける（cron の poll で10分ごと）。

  スレッドに「1,3」「採用 1 3」 … 採用。tasks.csv にタスクを足し、変更案をスレッドに投稿する
  スレッドに「見送り 2」         … 見送り（12か月は再提案しない）
  投稿に ❌                     … まだ決めていない語をすべて見送り
有効なのは config の approver_id の操作だけ。Shopify は変更しない（変更案まで）。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta

import changes as C
import kw_history as H
import tasks as T
from checks import claim_warnings, notation_problems
from common import JST, load_config, log, resolve, s2d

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


def make_plan(cfg: dict, row: dict) -> str:
    from shopify import Shopify
    from weekly import call_claude
    shop = Shopify(cfg)
    info = shop.page_info(row["target_url"]) if row["target_url"] else None
    src = [f"検索語: {row['term']}", f"施策の区分: {H.MEASURES[row['measure']]}", f"やること: {row['action']}",
           f"理由: {row['reason']}", f"つながる商品: {row['products']}", f"対象ページ: {row['target_url'] or '新しく作る'}"]
    if info:
        src += [f"現在の{a}: {b}" for a, b in info.items()]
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
        for r in adopted:
            try:
                plan = make_plan(cfg, r)
            except Exception as e:  # noqa: BLE001
                log(f"変更案の作成に失敗 {r['task_id']}: {e}")
                plan = f":warning: 変更案を作れませんでした。「{r['task_id']} の変更案を作って」と Claude に伝えてください"
            bot.post(f":memo: *{r['task_id']}「{r['term']}」の変更案*（Shopify は変更していません）\n{plan}\n\n"
                     f"実施したら「{r['task_id']} を○月○日に実施した」と Claude に伝えるか、tasks.csv を更新してください", thread_ts=ts)
        log(f"返信を処理: 採用 {[r['term'] for r in adopted]}、見送り {skipped}")


if __name__ == "__main__":
    main()
