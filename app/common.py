"""設定の読み込み、SQLite 接続、Slack 投稿など、各スクリプト共通の処理。"""
from __future__ import annotations

import os
import sqlite3
import sys
import tomllib
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
JST = ZoneInfo("Asia/Tokyo")
# GSC の日付は太平洋時間で区切られている（日本時間ではない）
GSC_TZ = ZoneInfo("America/Los_Angeles")


def load_config(path: Path | None = None) -> dict:
    with open(path or ROOT / "config.toml", "rb") as f:
        return tomllib.load(f)


def load_watchlist(cfg: dict) -> dict:
    with open(resolve(cfg["paths"]["watchlist"]), "rb") as f:
        return tomllib.load(f)


def resolve(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else ROOT / path


def log(msg: str) -> None:
    print(f"{datetime.now(JST):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    log(f"ERROR {msg}")
    sys.exit(code)


def today_gsc() -> date:
    return datetime.now(GSC_TZ).date()


def d2s(d: date) -> str:
    return d.isoformat()


def s2d(s: str) -> date:
    return date.fromisoformat(s)


def shift(s: str, days: int) -> str:
    return d2s(s2d(s) + timedelta(days=days))


def normpage(url: str | None) -> str | None:
    """URL を比較用のパスにそろえる: ドメインを外し、#目次 や ?引数 を落とし、%エンコードを戻す。"""
    if url is None:
        return None
    parts = urlsplit(url)
    return unquote(parts.path) or "/"


SCHEMA = """
-- サイト全体（検索語・ページの軸なし）。匿名化された検索語も含む正しい合計
CREATE TABLE IF NOT EXISTS site_daily (
  date TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, device)
);
-- ページ別。実測では匿名化された検索語の分が落ち、全体の約35%しか乗らない
CREATE TABLE IF NOT EXISTS page_daily (
  date TEXT NOT NULL, page TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, page, device)
);
-- 検索語×ページの明細。匿名化された検索語の行は含まれない
CREATE TABLE IF NOT EXISTS query_page_daily (
  date TEXT NOT NULL, query TEXT NOT NULL, page TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, query, page, device)
);
CREATE INDEX IF NOT EXISTS idx_qpd_query ON query_page_daily (query, date);
CREATE INDEX IF NOT EXISTS idx_qpd_page ON query_page_daily (page, date);
-- 生成AI（AI による概要・AI モード）経由。2026-05-18 以降。平均順位と検索語の軸は無い
CREATE TABLE IF NOT EXISTS ai_site_daily (
  date TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL, ctr REAL NOT NULL,
  PRIMARY KEY (date, device)
);
CREATE TABLE IF NOT EXISTS ai_page_daily (
  date TEXT NOT NULL, page TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL, ctr REAL NOT NULL,
  PRIMARY KEY (date, page, device)
);
-- 取得済みの日（ai=1 なら生成AIの分も取得済み）
CREATE TABLE IF NOT EXISTS fetched_days (
  date TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, ai INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fetch_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL, finished_at TEXT,
  range_start TEXT, range_end TEXT,
  dates_fetched INTEGER, rows_fetched INTEGER,
  status TEXT NOT NULL, message TEXT
);
-- 送った異常通知（同じ種類を cooldown_days の間は繰り返さないため）
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rule TEXT NOT NULL, data_date TEXT NOT NULL, sent_at TEXT NOT NULL, message TEXT
);
"""


def connect_db(cfg: dict) -> sqlite3.Connection:
    path = resolve(cfg["paths"]["db"])
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.create_function("normpage", 1, normpage, deterministic=True)
    return conn


# ---- Slack ----------------------------------------------------------------

class SlackNotConfigured(Exception):
    pass


def slack_post(cfg: dict, text: str) -> None:
    """Incoming Webhook に投稿する。URL は秘密なので env ファイルから読む。"""
    import requests
    from dotenv import dotenv_values

    env_file = cfg["slack"]["env_file"]
    url = os.environ.get("SLACK_WEBHOOK_URL") or (
        dotenv_values(env_file).get("SLACK_WEBHOOK_URL") if os.path.exists(env_file) else None)
    if not url:
        raise SlackNotConfigured(f"{env_file} に SLACK_WEBHOOK_URL がありません")
    for attempt in range(3):
        try:
            r = requests.post(url, json={"text": text}, timeout=20)
            if r.status_code == 200:
                return
            err = f"HTTP {r.status_code} {r.text[:200]}"
        except requests.RequestException as e:
            err = str(e)[:200]
        log(f"Slack 投稿に失敗（{attempt + 1}回目）: {err}")
    raise RuntimeError(f"Slack 投稿に失敗しました: {err}")


def deliver(cfg: dict, text: str, dry_run: bool) -> bool:
    """dry_run なら画面に出すだけ。Webhook 未設定でも画面に出して False を返す。"""
    if dry_run:
        print("----- Slack に送る文面（dry-run）-----\n" + text + "\n--------------------------------------")
        return False
    try:
        slack_post(cfg, text)
        log("Slack に投稿しました")
        return True
    except SlackNotConfigured as e:
        log(f"Slack 未設定のため画面に出します（{e}）")
        print(text)
        return False


def pct(new: float, old: float) -> str:
    if not old:
        return "—"
    return f"{(new / old - 1) * 100:+.0f}%"
