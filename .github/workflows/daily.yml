name: npay-digest

on:
  schedule:
    - cron: "17 0 * * *"   # 매일 09:17 KST
    - cron: "17 9 * * *"   # 매일 18:17 KST (오후에 올라온 글 보충)
  workflow_dispatch:        # 수동 실행 버튼
    inputs:
      force:
        description: "오늘 이미 보냈어도 전체 요약 다시 보내기"
        type: boolean
        default: true

permissions:
  contents: write           # data/state.json 커밋
  pages: write
  id-token: write

concurrency:
  group: npay-digest
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    environment:
      name: github-pages
      url: ${{ steps.deploy.outputs.page_url }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
      - run: pip install -r requirements.txt

      - name: Collect & build
        id: build
        continue-on-error: true
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
        run: python npay_digest.py --out site ${{ inputs.force && '--force-notify' || '' }}

      - name: Commit state
        run: |
          git config user.name "npay-digest-bot"
          git config user.email "actions@users.noreply.github.com"
          git add data/state.json
          git diff --cached --quiet || git commit -m "state: $(TZ=Asia/Seoul date +%F_%H%M)"
          git push

      - uses: actions/upload-pages-artifact@v3
        with:
          path: site
      - id: deploy
        uses: actions/deploy-pages@v4

      - name: Fail if build step failed
        if: steps.build.outcome == 'failure'
        run: |
          echo "::error::수집 또는 알림 실패 — 'Collect & build' 단계 로그를 확인하세요"
          exit 1
