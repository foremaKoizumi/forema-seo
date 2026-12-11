"""Slack に投稿する（Incoming Webhook）。

  python app/slack_post.py "本文"                  # 本文を投稿
  python app/slack_post.py --error weekly logs/x.log  # 失敗通知（ログの末尾を添える）
  python app/slack_post.py --test                  # 接続試験
"""
from __future__ import annotations

import argparse
import socket
from pathlib import Path

from common import deliver, load_config


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="?")
    ap.add_argument("--error", nargs=2, metavar=("JOB", "LOG"))
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = load_config()

    if args.error:
        job, log_path = args.error
        p = Path(log_path)
        tail = "\n".join(p.read_text(errors="replace").splitlines()[-15:]) if p.exists() else "(ログなし)"
        text = (f":x: *forema-seo の{job}ジョブが失敗しました*（{socket.gethostname()}）\n"
                f"ログ: `{log_path}`（README の「トラブル時の確認手順」参照）\n```\n{tail[-2500:]}\n```")
    elif args.test:
        text = ":white_check_mark: forema-seo から Slack への接続試験です。"
    else:
        text = args.text or ""
    if not text:
        ap.error("本文がありません")
    deliver(cfg, text, args.dry_run)


if __name__ == "__main__":
    main()
