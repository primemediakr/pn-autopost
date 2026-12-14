# 프라임뉴스코리아 자동 발행

정책브리핑 보도자료 → Gemini 기사 작성 → 원문 숫자 대조·주의 단어 검사 → pnews.co.kr 발행

- 수동 실행: [Actions] → [자동 발행] → [Run workflow] → mode 선택 (test / draft / run)
- 자동 실행 켜기: [Settings] → [Secrets and variables] → [Actions] → [Variables] → `SCHEDULE_MODE` = `run` (끄려면 변수 삭제)
- 필요한 Secrets: `WP_USER`, `WP_APP_PASSWORD`, `GEMINI_API_KEY`, `DATA_GO_KR_KEY`
- 검증에 걸린 기사는 발행하지 않고 워드프레스 '임시글'로 남김
