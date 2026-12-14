"""Slack の bot（foremaseo）としての投稿・リアクションとスレッドの読み取り。

週次レポート・異常通知は今までどおり Incoming Webhook（common.slack_post）。
承認制の下書きは、投稿の位置（ts）が要るので bot トークン（SLACK_BOT_TOKEN）で投稿する。
"""
from __future__ import annotations

import time

import requests
from dotenv import dotenv_values

from common import log


class SlackError(RuntimeError):
    pass


class SlackBot:
    def __init__(self, cfg: dict):
        self.token = dotenv_values(cfg["slack"]["env_file"]).get("SLACK_BOT_TOKEN")
        if not self.token:
            raise SlackError(f"{cfg['slack']['env_file']} に SLACK_BOT_TOKEN がありません")
        self.channel = cfg["approval"]["channel_id"]

    def call(self, method: str, http: str = "get", **params) -> dict:
        for attempt in range(4):
            try:
                kw = {"params": params} if http == "get" else {"json": params}
                r = requests.request(http, f"https://slack.com/api/{method}", timeout=30,
                                     headers={"Authorization": f"Bearer {self.token}"}, **kw)
            except requests.RequestException as e:
                err = str(e)[:200]
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", "5")))
                err = "429"
                continue
            d = r.json()
            if not d.get("ok"):
                raise SlackError(f"{method}: {d.get('error')}")
            return d
        raise SlackError(f"{method}: 通信に失敗 {err}")

    def post(self, text: str, thread_ts: str | None = None) -> str:
        p = {"channel": self.channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            p["thread_ts"] = thread_ts
        ts = self.call("chat.postMessage", http="post", **p)["ts"]
        log(f"Slack（bot）に投稿しました ts={ts}")
        return ts

    def reactions(self, ts: str) -> dict[str, list[str]]:
        """{リアクション名: [付けた人の ID]}。"""
        d = self.call("reactions.get", channel=self.channel, timestamp=ts, full="true")
        return {r["name"]: r.get("users", []) for r in d.get("message", {}).get("reactions", [])}

    def replies(self, thread_ts: str) -> list[dict]:
        d = self.call("conversations.replies", channel=self.channel, ts=thread_ts, limit=200)
        return d.get("messages", [])
