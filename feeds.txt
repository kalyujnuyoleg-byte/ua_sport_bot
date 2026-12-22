name: Ukrainian sport news bot

on:
  schedule:
    - cron: "*/15 * * * *"   # кожні 15 хвилин (GitHub може запізнюватись)
  workflow_dispatch: {}        # ручний запуск з вкладки Actions

permissions:
  contents: write              # щоб зберігати seen.json у репозиторії

concurrency:
  group: ua-sport-bot
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Run bot
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          # необов'язково: якісніший переклад через Claude (секрет ANTHROPIC_API_KEY)
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          MAX_POSTS_PER_RUN: "5"
          MAX_AGE_HOURS: "24"
        run: python bot.py

      - name: Save state
        if: always()
        run: |
          if [ -f seen.json ] && [ -n "$(git status --porcelain seen.json)" ]; then
            git config user.name "sport-news-bot"
            git config user.email "sport-news-bot@users.noreply.github.com"
            git add seen.json
            git commit -m "update seen.json"
            git pull --rebase origin "${GITHUB_REF_NAME}" || true
            git push
          fi
