"""承認待ちの下書きを確認し、✅ なら Shopify に反映する（cron で10分ごと）。

  ✅（white_check_mark / heavy_check_mark）… 反映。直前に記事を読み直し、下書き時の「前」と違えば反映しない（競合）
  ❌（x）                                   … 見送り
  スレッドへの返信                           … その指示で下書きを作り直し、同じスレッドに投稿
  ⏪（rewind）                               … 反映から revert_days 日以内なら元に戻す
  posted から expire_days 日                 … 期限切れ（確認の対象から外す。タスクは「提案」のまま）

有効なのは config の approver_id（担当者本人）の操作だけ。
承認待ちも、戻せる期間の反映済みも無ければ、Slack にも Shopify にも問い合わせずに終わる（ログも出さない）。

  python app/approve.py
"""
from __future__ import annotations

from datetime import datetime, timedelta

import changes as C
import tasks as T
from common import JST, connect_db, load_config, log, resolve

OK = {"white_check_mark", "heavy_check_mark"}
NG = {"x"}
REWIND = {"rewind"}


def main() -> None:
    cfg = load_config()
    ap = cfg["approval"]
    if not ap.get("enabled", False):
        return
    cpath = C.path_of(cfg)
    crow = C.load(cpath)
    now = datetime.now(JST)
    revert_until = timedelta(days=int(ap["revert_days"]))
    active = [r for r in crow if r["status"] == C.PENDING or
              (r["status"] == C.APPLIED and r["applied_at"] and now - C.parse(r["applied_at"]) < revert_until)]
    if not active:
        return

    from shopify import Shopify
    from slackbot import SlackBot
    bot, approver = SlackBot(cfg), ap["approver_id"]
    shop = None
    tpath = resolve(cfg["paths"]["tasks"])
    T.git_pull()
    crow, trows = C.load(cpath), T.load(tpath)
    by_id = {r["change_id"]: r for r in crow}
    active = [by_id[r["change_id"]] for r in active if r["change_id"] in by_id]
    tasks = {t["id"]: t for t in trows}
    dirty, errors = [], []

    def by_me(reacts: dict, names: set) -> bool:
        return any(approver in reacts.get(n, []) for n in names)

    def set_task(tid: str, **kw) -> None:
        if tid in tasks:
            tasks[tid].update(kw)

    def reply(row: dict, text: str) -> None:
        bot.post(text, thread_ts=row["slack_thread_ts"])

    for row in active:
        cid = row["change_id"]
        try:
            reacts = bot.reactions(row["slack_ts"])
            if row["status"] == C.APPLIED:
                if by_me(reacts, REWIND) and "取り消し不可" not in row["note"]:
                    shop = shop or Shopify(cfg)
                    err = C.revert(cfg, row, shop)
                    if err:
                        row["note"] = (row["note"] + " 取り消し不可").strip()
                        reply(row, f":warning: {cid} を元に戻せませんでした: {err}")
                    else:
                        row["status"], row["decided_at"] = C.REVERTED, C.now()
                        t = tasks.get(row["task_id"], {})
                        set_task(row["task_id"], status=T.STATUS_SKIPPED, done_date="",
                                 note=(t.get("note", "") + f" {cid} を取り消し").strip())
                        reply(row, f":rewind: {cid} を元に戻しました（反映前の値に戻っていることを確認済み）")
                    dirty.append(cid)
                continue

            # ---- 承認待ち
            if by_me(reacts, NG):
                row["status"], row["decided_at"] = C.SKIPPED, C.now()
                set_task(row["task_id"], status=T.STATUS_SKIPPED)
                reply(row, f":x: {cid} を見送りにしました（Shopify は変更していません）")
                dirty.append(cid)
                continue

            if by_me(reacts, OK):
                today = now.strftime("%Y-%m-%d")
                applied_today = sum(1 for r in crow if r["applied_at"][:10] == today)
                if applied_today >= int(ap["max_apply_per_day"]):
                    if f"上限待ち{today}" not in row["note"]:
                        row["note"] = (row["note"] + f" 上限待ち{today}").strip()
                        reply(row, f":hourglass: 今日の反映が上限（{ap['max_apply_per_day']}件）に達したため、"
                                   f"{cid} は明日以降に反映します")
                        dirty.append(cid)
                    continue
                shop = shop or Shopify(cfg)
                art = shop.article_by_id(row["article_id"])
                fields = list(C.changed_fields(row))
                row["decided_at"] = C.now()
                if not art:
                    row["status"] = C.FAILED
                    reply(row, f":warning: {cid}: 記事が見つかりません（削除された可能性）。反映していません")
                elif not C.matches(art, C.before(row), fields):
                    row["status"] = C.CONFLICT
                    reply(row, f":warning: {cid}: 下書きの後に記事が変更されていたため、反映していません。"
                               "必要なら「{0} をもう一度下書きして」と Claude に伝えてください".format(row["task_id"]))
                else:
                    shop.update_article_seo(row["article_id"], C.changed_fields(row), art)
                    art2 = shop.article_by_id(row["article_id"])
                    if C.matches(art2, C.after(row), fields):
                        row["status"], row["applied_at"] = C.APPLIED, C.now()
                        set_task(row["task_id"], status=T.STATUS_DONE, done_date=today)
                        reply(row, f":white_check_mark: {cid} を反映しました（<https://fore-ma.com{row['url']}|ページ>）。"
                                   f"元に戻すには、下書きの投稿に :rewind: を付けてください（{ap['revert_days']}日以内）")
                    else:
                        row["status"] = C.FAILED
                        reply(row, f":warning: {cid}: 反映後の値が下書きと一致しません。Shopify で確認してください")
                dirty.append(cid)
                continue

            # ---- 作り直しの指示（スレッドへの返信）
            msgs = bot.replies(row["slack_thread_ts"])
            floor = max(float(row["slack_ts"]), float(row["handled_reply_ts"] or 0))
            new = [m for m in msgs if m.get("user") == approver and not m.get("bot_id")
                   and float(m["ts"]) > floor and m.get("text", "").strip()]
            if new:
                from draft import draft_text, expires_label, make_draft, new_change_row
                shop = shop or Shopify(cfg)
                art = shop.article_by_id(row["article_id"])
                last_ts = max((m["ts"] for m in new), key=float)
                row["handled_reply_ts"] = last_ts
                if not art:
                    row["status"] = C.FAILED
                    reply(row, f":warning: {cid}: 記事が見つからないため作り直せません")
                    dirty.append(cid)
                    continue
                feedback = "\n".join(m["text"] for m in sorted(new, key=lambda m: float(m["ts"])))
                task = tasks.get(row["task_id"]) or {"id": row["task_id"], "proposed_date": "", "title": "",
                                                     "target_page": row["url"], "target_query": "",
                                                     "evidence": "", "action": ""}
                conn = connect_db(cfg)
                d, warns = make_draft(cfg, conn, task, art, feedback=feedback, previous=C.after(row))
                nrow = new_change_row(crow, task, art, d, warns)
                nrow["slack_thread_ts"], nrow["handled_reply_ts"] = row["slack_thread_ts"], last_ts
                nrow["slack_ts"] = bot.post(draft_text(nrow, task, warns, expires_label(cfg), redo=True),
                                            thread_ts=row["slack_thread_ts"])
                row["status"], row["decided_at"] = C.SUPERSEDED, C.now()
                row["note"] = (row["note"] + f" → {nrow['change_id']}").strip()
                crow.append(nrow)
                dirty.append(cid)
                continue

            # ---- 期限切れ
            if now - C.parse(row["posted_at"]) >= timedelta(days=int(ap["expire_days"])):
                row["status"], row["decided_at"] = C.EXPIRED, C.now()
                reply(row, f":zzz: {cid} は{ap['expire_days']}日たったため期限切れにしました（Shopify は変更していません）。"
                           f"やり直す時は「{row['task_id']} をもう一度下書きして」と Claude に伝えてください")
                dirty.append(cid)
        except Exception as e:  # noqa: BLE001 — 1件の失敗で他を止めない
            log(f"ERROR {cid}: {e}")
            errors.append(f"{cid}: {e}")

    if dirty:
        C.save(cpath, crow)
        T.save(tpath, trows)
        log(f"処理: {', '.join(dirty)}")
        T.git_sync([cpath, tpath], f"承認の処理（{', '.join(dirty)}）")
    if errors:
        raise SystemExit("失敗: " + "；".join(errors))


if __name__ == "__main__":
    main()
