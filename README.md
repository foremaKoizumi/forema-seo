# forema-seo

fore-ma.com の SEO 改善を自動化する仕組み。Google Search Console のデータを VPS で日次取得し、
異常時の通知（日次）と改善タスクの提案（週次、`claude -p`）を Slack `#claude` に送る。

> 構成・設定変更・トラブル時の確認手順はフェーズ3で追記する。

## 配置（VPS `seo-vps`、ユーザー `seo`）

```
/home/seo/forema-seo/     このリポジトリ
  app/        スクリプト
  config.toml 設定（秘密情報は書かない）
  data/       SQLite（git 管理外）
  logs/       実行ログ（git 管理外）
  work/       claude -p の作業場所（git 管理外）
  .venv/      Python 仮想環境（git 管理外）
/home/seo/.secrets/       秘密情報（権限600、work/ の外）
  gsc-sa.json   GSC 読み取り用サービスアカウントの鍵
  claude.env    Claude Code の長期トークン（2026-12-09 発行、1年で失効 → 2027-12 前に再発行）
```

## GSC データ（`data/gsc.sqlite`）

| テーブル | 軸 | 用途 |
|---|---|---|
| `site_daily` | 日 × デバイス | サイト全体の合計。異常検知はこれを使う |
| `page_daily` | 日 × ページ × デバイス | ページ別の合計 |
| `query_page_daily` | 日 × 検索語 × ページ × デバイス | 明細。**匿名化された検索語の行は含まれないので、合算しても全体と一致しない** |
| `fetch_runs` | 実行ごと | 取得履歴とエラー |

- GSC の「日」は**太平洋時間**で区切られている（日本時間ではない）
- 確定済みのデータ（`dataState=final`、通常2〜3日遅れ）だけを保存する
- 毎回、直近10日分は取り直して置き換える。欠けている日があれば自動で埋める

```
.venv/bin/python app/fetch_gsc.py --check   # 接続確認
.venv/bin/python app/fetch_gsc.py           # 取得（初回は16ヶ月分）
```
