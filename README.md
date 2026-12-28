# npay-digest — 네이버페이 적립 링크 일일 정리

커뮤니티(기본: 개드립 핫딜)에 매일 올라오는 `[네이버페이] 일일적립` 글에서 적립 링크를 모아
**오늘 새로 뜬 클릭적립 / 최근 클릭적립 / 일일 루틴**으로 정리합니다.

- 체크박스 + "전부 열기"가 있는 모바일용 HTML 페이지 (`site/index.html`, GitHub Pages 배포)
- 날짜별 기록 (`site/daily/YYYY-MM-DD.md`·`.html`, 워크플로가 커밋해 두어 Pages 에서 지난 기록으로 볼 수 있음)
- 디스코드 알림: 오늘 적립 가능 금액(클릭적립은 최신 글 제목의 합계 기준) + 정리 페이지 바로가기
  (`notify_always: false` 면 새 클릭적립이 있을 때만, `true` 면 매번). 텔레그램도 선택 지원
- `naver.com`, `adison.co` 도메인 링크만 통과 — 단축 URL·일괄열기·외부 링크는 버림
- 링크를 **모으기만** 합니다. 로그인/자동 클릭으로 적립을 대신 받지 않습니다.

## 로컬 실행
```bash
pip install -r requirements.txt
python npay_digest.py --no-notify        # site/index.html 생성
python -m pytest -q tests                  # 파서 테스트
```

## GitHub Actions로 매일 자동 실행
1. 이 폴더를 새 GitHub 저장소로 push
2. Settings → Pages → Source: **GitHub Actions**
3. (선택) Settings → Secrets → Actions 에 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` 추가
   - @BotFather 로 봇 생성 → 봇에게 메시지 한 번 보낸 뒤
     `https://api.telegram.org/bot<TOKEN>/getUpdates` 에서 chat id 확인
   - 디스코드: 채널 설정 → 연동 → 웹후크 → 새 웹후크 → **웹후크 URL 복사** → Secret `DISCORD_WEBHOOK_URL`
4. `config.yaml` 의 `page_url` 에 Pages 주소 입력
5. Actions 탭에서 `npay-digest` → Run workflow 로 첫 실행

기본 스케줄: 매일 09:17, 18:17 (KST). `.github/workflows/daily.yml` 에서 변경.

## 구조
| 파일 | 역할 |
|---|---|
| `npay_digest.py` | 수집 → 파싱 → 중복 제거(state) → HTML/MD 렌더 → 텔레그램 |
| `config.yaml` | 소스(목록 URL·제목 키워드·본문 셀렉터), 허용 도메인, 고정 루틴 |
| `data/state.json` | 본 링크 기록 (`first_seen`으로 "오늘 새로" 판단, 30일 보관) |

중복 키: 클릭적립은 `eventId`, Adison 광고는 광고 ID, 그 외는 정규화한 URL.
클릭적립 `eventId`에 들어있는 날짜(`cr_2026122601…`, `…_261226`)로 이벤트 날짜를 추정합니다.

## 소스 추가
`config.yaml` 의 `sources` 에 항목을 추가하세요. 필요한 건
목록 URL, 글 ID 정규식, 글 URL 템플릿, 본문 CSS 셀렉터 4가지입니다. EUC-KR 사이트는 `encoding: euc-kr`.

## 주의
- 사이트 HTML 구조가 바뀌면 `content_selectors` / `post_id_regex` 를 고쳐야 합니다.
  본문 셀렉터를 못 찾으면 페이지 전체에서 허용 도메인 링크만 뽑습니다.
- 요청 간격 1.5초, 하루 2회 수 페이지만 읽습니다. 출처 사이트 이용약관을 확인하고 쓰세요.
