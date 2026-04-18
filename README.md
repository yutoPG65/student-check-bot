# Student Check Bot

Discord上で特定の生徒の発言を監視し、過去ログを参照しながら前提ズレや質問の取り違えをやわらかく確認するbotです。

## 必要なファイル

- `student_check_bot.py`
- `requirements.txt`
- `render.yaml`

## 使う環境変数

- `DISCORD_TOKEN`
- `OPENAI_API_KEY`
- `OPENAI_MODEL`
- `TARGET_STUDENT_ID`
- `TEACHER_USER_ID`
- `CHECK_CONFIDENCE_THRESHOLD`
- `DISCORD_HISTORY_LIMIT`
- `BOT_DB_PATH`

## ローカル起動

```bash
python3 -m pip install -r requirements.txt
export DISCORD_TOKEN="your_discord_bot_token"
export OPENAI_API_KEY="your_openai_api_key"
export OPENAI_MODEL="gpt-5.4-mini"
export TARGET_STUDENT_ID="student_discord_user_id"
export TEACHER_USER_ID="teacher_discord_user_id"
python3 student_check_bot.py
```

## Renderでの起動

このリポジトリをGitHubへアップして、Renderで `Background Worker` としてデプロイします。

- Build Command: `pip install -r requirements.txt`
- Start Command: `python student_check_bot.py`

`render.yaml` を使う場合は、Render側でリポジトリを選ぶだけで基本設定を読み込めます。

## 注意

今のbotはローカルSQLiteを使っています。
そのため、Renderで再デプロイや再起動が発生すると履歴が消える可能性があります。
長期運用するなら、後で外部DBへの移行をおすすめします。
