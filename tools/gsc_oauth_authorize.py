"""GSC 読み取り用の更新用トークンを、個人の Google アカウントで一度だけ発行する（Mac で実行）。

ブラウザが開くので、GSC のオーナーのアカウントでログインして許可する。
トークンは画面に出さず、--out のファイル（権限600）に書く。VPS へは scp で送る。

  .venv/bin/python tools/gsc_oauth_authorize.py --client <OAuthクライアントのJSON> --out <保存先>

トークンが失効した時（パスワード変更・アクセス取り消し・半年未使用など）も、これを再実行すればよい。
"""
from __future__ import annotations

import argparse
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--client", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--site", default="https://fore-ma.com/")
    args = ap.parse_args()

    flow = InstalledAppFlow.from_client_secrets_file(args.client, SCOPES)
    # prompt=consent で毎回確実に更新用トークンを受け取る
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        sys.exit("更新用トークンが返ってきませんでした。もう一度実行してください。")

    sites = build("searchconsole", "v1", credentials=creds, cache_discovery=False).sites().list().execute()
    found = [(s["siteUrl"], s["permissionLevel"]) for s in sites.get("siteEntry", [])]
    print("このアカウントで見えるプロパティ:", found)
    if not any(u == args.site for u, _ in found):
        sys.exit(f"{args.site} が見えません。GSC のオーナーのアカウントで許可したか確認してください。保存はしていません。")

    old = os.umask(0o077)
    try:
        with open(args.out, "w") as f:
            f.write(creds.to_json())
    finally:
        os.umask(old)
    os.chmod(args.out, 0o600)
    print("保存しました（中身は表示していません）")


if __name__ == "__main__":
    main()
