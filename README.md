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
  gsc-oauth-token.json  GSC 読み取り用の更新用トークン（個人の Google アカウントで認可）
  claude.env            Claude Code の長期トークン（2026-12-09 発行、1年で失効 → 2027-12 前に再発行）
```

## GSC の認証

個人の Google アカウント（GSC のオーナー）で一度だけ認可した、読み取り専用の更新用トークンを使う。
サービスアカウントは GSC のユーザー追加が「メールアドレスが見つかりません」で通らなかったため使っていない。

- GCP プロジェクト「API Project」→ Google Auth Platform。対象=外部・**本番環境**（「テスト」に戻すとトークンが7日で失効する）、ロゴ無し（入れると審査が必要になる）
- クライアント: デスクトップアプリ `forema-seo-mac`

トークンが失効した時（Google アカウントのパスワード変更、アクセス取り消し、6ヶ月未使用など）は、
GCP からクライアントの JSON をダウンロードし、Mac で次を実行する（ブラウザで許可→トークンは画面に出さず VPS へ送る）:

```
cd ~/dev/forema-seo && T=$(mktemp) && .venv/bin/python tools/gsc_oauth_authorize.py --client <クライアントのJSON> --out "$T" \
  && scp -q "$T" seo-vps:/home/seo/.secrets/gsc-oauth-token.json \
  && ssh seo-vps 'chown seo:seo /home/seo/.secrets/gsc-oauth-token.json && chmod 600 /home/seo/.secrets/gsc-oauth-token.json'; rm -f "$T"
```

Mac 側の `.venv` は `python3 -m venv .venv && .venv/bin/pip install google-auth-oauthlib google-api-python-client` で作る。

## GSC データ（`data/gsc.sqlite`）

| テーブル | 軸 | 用途 |
|---|---|---|
| `site_daily` | 日 × デバイス | サイト全体の合計。異常検知はこれを使う |
| `page_daily` | 日 × ページ × デバイス | ページ別の合計 |
| `query_page_daily` | 日 × 検索語 × ページ × デバイス | 明細。**匿名化された検索語の行は含まれないので、合算しても全体と一致しない** |
| `fetch_runs` | 実行ごと | 取得履歴とエラー |

- **検索語の匿名化**: 2026-12 の実測で、検索語（＝明細）まで分かるクリックは全体の約35%。page 軸で取っても同じく減る。
  サイト全体の数値は `site_daily` だけが正しい
- 対象は `https://fore-ma.com/` のみ。`https://www.fore-ma.com/` は301で転送されるので空、`blog.fore-ma.com` は旧ブログで対象外
- GSC の「日」は**太平洋時間**で区切られている（日本時間ではない）
- 確定済みのデータ（`dataState=final`、通常2〜3日遅れ）だけを保存する
- 毎回、直近10日分は取り直して置き換える。欠けている日があれば自動で埋める

```
.venv/bin/python app/fetch_gsc.py --check   # 接続確認
.venv/bin/python app/fetch_gsc.py           # 取得（初回は16ヶ月分）
```
