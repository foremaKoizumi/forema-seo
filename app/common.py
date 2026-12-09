"""設定の読み込みと SQLite 接続など、各スクリプト共通の処理。"""
from __future__ import annotations

import sqlite3
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
JST = ZoneInfo("Asia/Tokyo")
# GSC の日付は太平洋時間で区切られている（日本時間ではない）
GSC_TZ = ZoneInfo("America/Los_Angeles")


def load_config(path: Path | None = None) -> dict:
    with open(path or ROOT / "config.toml", "rb") as f:
        return tomllib.load(f)


def resolve(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else ROOT / path


def log(msg: str) -> None:
    print(f"{datetime.now(JST):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


SCHEMA = """
-- サイト全体（検索語・ページの軸なし）。匿名化された検索語も含む正しい合計
CREATE TABLE IF NOT EXISTS site_daily (
  date TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, device)
);
-- ページ別（検索語の軸なし）。ページ単位の合計はこちらが正しい
CREATE TABLE IF NOT EXISTS page_daily (
  date TEXT NOT NULL, page TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, page, device)
);
-- 検索語×ページの明細。匿名化された検索語の行は含まれないので、合算しても全体には一致しない
CREATE TABLE IF NOT EXISTS query_page_daily (
  date TEXT NOT NULL, query TEXT NOT NULL, page TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL,
  ctr REAL NOT NULL, position REAL NOT NULL,
  PRIMARY KEY (date, query, page, device)
);
CREATE INDEX IF NOT EXISTS idx_qpd_query ON query_page_daily (query, date);
CREATE INDEX IF NOT EXISTS idx_qpd_page ON query_page_daily (page, date);
CREATE TABLE IF NOT EXISTS fetch_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL, finished_at TEXT,
  range_start TEXT, range_end TEXT,
  dates_fetched INTEGER, rows_fetched INTEGER,
  status TEXT NOT NULL, message TEXT
);
"""


def connect_db(cfg: dict) -> sqlite3.Connection:
    path = resolve(cfg["paths"]["db"])
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def die(msg: str, code: int = 1) -> None:
    log(f"ERROR {msg}")
    sys.exit(code)
