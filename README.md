# forema-seo

fore-ma.com の SEO 改善を自動化する仕組み。Google Search Console（GSC）のデータを VPS で毎日取得し、

- **日次（毎朝 7:00）**: 検索流入に異常がある時だけ Slack `#claude` に通知する（Claude は使わない）
- **週次（月曜 7:30）**: 改善タスク3〜5件と、実施済みタスクの効果検証を Slack に送り、`tasks.csv` に記録する

Shopify のページやテーマを自動で書き換える処理は持たない（提案まで）。

## 構成

```
cron（ユーザー seo の crontab、時刻は日本時間）
 ├─ 毎日 7:00   bin/run.sh daily  : fetch_gsc.py → anomaly_check.py →（異常時のみ）Slack
 └─ 月曜 7:30   bin/run.sh weekly : fetch_gsc.py → weekly.py（集計 → claude -p → 検査 → Slack・tasks.csv）→ backup.py
 失敗したらどのジョブも Slack にエラー通知（ログの末尾つき）
```

| ファイル | 役割 |
|---|---|
| `app/fetch_gsc.py` | GSC から取得して `data/gsc.sqlite` に保存。初回16ヶ月、以後は差分＋直近10日の取り直し |
| `app/anomaly_check.py` | 日次の異常検知 |
| `app/weekly.py` | 週次: Python で ID 付きの集計表を作り、`claude -p` に渡し、返った JSON を検査して投稿・記録 |
| `app/tasks.py` | `tasks.csv` の読み書き、効果検証の計算、GitHub への反映 |
| `app/backup.py` | 確定した月の GSC データを `backup/gsc/YYYY-MM/` に書き出して GitHub へ |
| `app/slack_post.py` | Slack 投稿（`--test` で接続試験） |
| `bin/run.sh` | cron の入口（ロック、ログ、失敗通知） |
| `prompts/weekly.md` | 週次分析の指示文（自由に編集してよい） |
| `config.toml` | 閾値・期間などの設定 |
| `watchlist.toml` | サプリ関連として追う検索語・商品・記事 |
| `tasks.csv` | 改善タスクの履歴（GitHub 上でも編集できる） |

### 配置（VPS `seo-vps`、ユーザー `seo`）

```
/home/seo/forema-seo/     このリポジトリ（git clone）
  data/       SQLite（git 管理外）
  logs/       実行ログ（git 管理外、90日で削除）
  work/       週次の集計表と Claude の出力（git 管理外、180日で削除）。claude -p はここで動く
  .venv/      Python 仮想環境（git 管理外）
/home/seo/.secrets/       秘密情報（権限600、work/ の外。Claude からは読めない）
  gsc-oauth-token.json  GSC 読み取り用の更新用トークン
  claude.env            Claude Code の長期トークン（2026-12-09 発行、1年で失効 → 2027-12 前に再発行）
  slack.env             Slack の Incoming Webhook URL（SLACK_WEBHOOK_URL=...）
```

## 週次分析で Claude に任せないこと

- 数値の計算はすべて Python が行い、Claude には ID 付きの表として渡す（`work/weekly_input_<日付>.md`）
- Claude は `--tools ""` で動かすので、ファイル・ネット・コマンドには触れない
- 返ってきた JSON は Python が検査する: 根拠の ID が実在するか／数値が表にあるか／表記ルール（細菌）。
  不合格なら理由を添えて1回だけやり直させ、それでも残った点は Slack の末尾に :warning: で明記する
- 効果検証の数値も Python が計算する（Claude は一言コメントを添えるだけ）

## 設定の変え方

設定ファイルは Mac の `~/dev/forema-seo` で編集して push するか、GitHub 上で直接編集する。
週次ジョブは毎回 `git pull` するので次の月曜から反映される。日次・すぐ反映したい場合は VPS で `git pull`。

| 変えたいこと | 場所 |
|---|---|
| 異常通知の閾値（−20%、−50%）、取得停止の日数、通知の間隔 | `config.toml` の `[anomaly]` |
| 週次の比較期間（28日）、「あと一歩」の順位帯、表の行数、効果検証の日数 | `config.toml` の `[weekly]` |
| サプリ関連の検索語・商品・記事 | `watchlist.toml` |
| 週次の分析観点・出力の書き方・表記ルール | `prompts/weekly.md` |
| 週次で使う Claude のモデル | `config.toml` の `[weekly] model` |
| 実行時刻 | VPS で `crontab -e`（ユーザー seo） |

## タスクの状態を更新する

`tasks.csv` の `status` は `提案`（初期値）→ `実施済み` か `見送り`。実施したら `done_date`（実施日 YYYY-MM-DD）も入れる。
実施日から28日たつと、次の週次で実施前後28日を比べた結果が `effect` に入り、Slack に載る。

更新方法（どちらでもよい）:
1. **Claude Code に頼む**: 「T003 を 12/15 に実施した」「T005 は見送り」と伝える
2. **GitHub で直接編集**: リポジトリの `tasks.csv` → 鉛筆アイコン → 該当行の `提案` を `実施済み` に、`done_date` 欄に日付 → Commit

## 手動で動かす（VPS で `su - seo` してから `cd ~/forema-seo`）

```
.venv/bin/python app/fetch_gsc.py --check          # GSC 接続確認
.venv/bin/python app/anomaly_check.py --dry-run    # 異常検知（送らずに表示）
.venv/bin/python app/anomaly_check.py --week-drop -1 --day-drop -1 --force   # 試験: 必ず通知が出る（実際に送る）
.venv/bin/python app/weekly.py --no-claude         # 週次の集計表だけ作る
.venv/bin/python app/weekly.py --dry-run           # 週次を Claude まで通すが、投稿・記録はしない
.venv/bin/python app/slack_post.py --test          # Slack 接続試験
bin/run.sh daily                                   # cron と同じ動き（ログは logs/）
```

## トラブル時の確認手順

1. **Slack にエラー通知が来た／何も来ない**: `ssh seo-vps` → `su - seo` → `ls -t ~/forema-seo/logs | head` で最新ログを開く。
   cron 自体が動いたかは `grep CRON /var/log/syslog | tail`（root で）
2. **「GSC API エラー 401 / invalid_grant」**: GSC のトークン失効（Google アカウントのパスワード変更、アクセス取り消し、
   6ヶ月未使用など）。下の「GSC の再認可」を行う
3. **「claude -p が失敗」「Not logged in」**: Claude の長期トークン失効（発行から1年）。Mac で `claude setup-token` →
   VPS で `su - seo` → `read -rs -p "token: " T && umask 077 && printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$T" > ~/.secrets/claude.env && unset T`
   （1行ずつ入力し、トークンは貼るだけ。画面には出ない）
4. **「Slack 投稿に失敗」**: Webhook URL が無効化された可能性。Slack で再発行して `~/.secrets/slack.env` を書き換える
5. **「GSC の確定データが○日前で止まっています」**: まず `fetch_gsc.py --check`。通るなら GSC 側の遅延（数日続くことがある）
6. **「git push 失敗」**（tasks.csv・バックアップ）: GitHub 上の編集と衝突した可能性。VPS で `git status` と `git pull` を確認
7. **週次の :warning:（自動検査で解消しなかった点）**: `work/weekly_input_<日付>.md`（Claude に渡した表）と
   `work/weekly_output_<日付>.json` を見比べる

## GSC データ（`data/gsc.sqlite`）

| テーブル | 軸 | 用途 |
|---|---|---|
| `site_daily` | 日 × デバイス | サイト全体の合計。**全体の数値はこれだけが正しい** |
| `page_daily` | 日 × ページ × デバイス | ページ別 |
| `query_page_daily` | 日 × 検索語 × ページ × デバイス | 明細 |
| `ai_site_daily` / `ai_page_daily` | 日 × (ページ ×) デバイス | AI による概要・AI モード経由（2026-05-18〜。平均順位・検索語は無い） |
| `fetched_days` / `fetch_runs` / `alerts` | | 取得済みの日・取得履歴・送った異常通知 |

- **検索語の匿名化**: 2026-12 の実測で、検索語まで分かるクリックは全体の約35%。page 軸で取っても同じく減る
- 生成AI の分は全体の内数とみられる（Google は明記していない）。足し合わせない
- ページは比較時に `#目次` や `?引数` を外してそろえる（`normpage`）。URL 変更（301）で旧 URL が0になることがある
- 対象は `https://fore-ma.com/` のみ。`https://www.fore-ma.com/` は301で転送されるので空、`blog.fore-ma.com` は旧ブログで対象外
- GSC の「日」は**太平洋時間**で区切られている（日本時間ではない）。確定データ（`dataState=final`、通常2〜3日遅れ）だけを保存する
- バックアップ: 確定した月から順に `backup/gsc/YYYY-MM/*.csv.gz`（GitHub）。GSC は16ヶ月より古いデータを消すため、長期の記録はここが唯一

## GSC の認証

個人の Google アカウント（GSC のオーナー）で一度だけ認可した、読み取り専用の更新用トークンを使う。
サービスアカウントは GSC のユーザー追加が「メールアドレスが見つかりません」で通らなかったため使っていない。

- GCP プロジェクト「API Project」→ Google Auth Platform。対象=外部・**本番環境**（「テスト」に戻すとトークンが7日で失効する）、ロゴ無し（入れると審査が必要になる）
- クライアント: デスクトップアプリ `forema-seo-mac`

### GSC の再認可

GCP からクライアントの JSON をダウンロードし、Mac で次を実行する（ブラウザで許可→トークンは画面に出さず VPS へ送る）:

```
cd ~/dev/forema-seo && T=$(mktemp) && .venv/bin/python tools/gsc_oauth_authorize.py --client <クライアントのJSON> --out "$T" \
  && scp -q "$T" seo-vps:/home/seo/.secrets/gsc-oauth-token.json \
  && ssh seo-vps 'chown seo:seo /home/seo/.secrets/gsc-oauth-token.json && chmod 600 /home/seo/.secrets/gsc-oauth-token.json'; rm -f "$T"
```

Mac 側の `.venv` は `python3 -m venv .venv && .venv/bin/pip install google-auth-oauthlib google-api-python-client` で作る。
