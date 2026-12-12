# Envelope Stock Alert Bot v2 (KR & US Top 2000 / ntfy + cron-job.org)

한국장(코스피·코스닥 거래대금 상위 500)과 미국장(NYSE·NASDAQ·AMEX 시가총액 상위 2,000 + 관심종목)을 스캔해 아래 두 가지 엔벨로프 조건에 해당하는 종목을 **ntfy** 앱으로 푸시 알림하는 자동화 봇입니다.

1. **전략 1:** 엔벨로프 (20, 20) 하단 `±lower_tol_pct%` 도달 종목
2. **전략 2:** 최근 `lookback_bars`(기본 20봉) 이내 엔벨로프 (10, 10) 상단 도달 후 하단 `±lower_tol_pct%` 최초 도달 종목
3. **쿨타임:** 한 번 포착된 종목은 `cooldown_days`(기본 3일) 동안 동일 전략 재알림 차단 (`alert_history.json` 자동 기록)
4. **미국장 시총 상위 종목 수집:** 1순위 나스닥 공식 스크리너 API → 2순위 GitHub 미러 JSON → 3순위 S&P500·나스닥100 자동 백업 (`config.json`의 `us.top_n_by_marcap`으로 개수 조절 가능)

---

## 빠른 설치 순서

### 1. GitHub 저장소 업로드
이 ZIP 파일의 압축을 풀고, 안의 모든 파일(`.github/workflows/stock_alert.yml` 포함)을 GitHub 새 저장소(Private 권장) 루트에 그대로 업로드(커밋)합니다.

> 주의: 웹 브라우저 드래그 업로드 시 숨김 폴더(`.github`)가 빠질 수 있으니, 업로드 후 저장소에 `.github/workflows/stock_alert.yml` 경로가 보이는지 반드시 확인하세요.

### 2. ntfy 앱 설정 & GitHub Secret 등록
1. 스마트폰에 **ntfy** 앱 설치 후 추측하기 어려운 무작위 토픽명을 구독합니다. (예: `env-alert-9x4k2p7m`)
2. GitHub 저장소 **Settings → Secrets and variables → Actions → New repository secret**:
   - `NTFY_TOPIC` = 구독한 토픽명
   - (선택) 한국장/미국장 알림방을 나누고 싶으면 `NTFY_TOPIC_KR`, `NTFY_TOPIC_US` 추가 등록

### 3. GitHub 토큰 발급 (cron-job.org 연동용)
1. GitHub **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
2. Repository access에서 이 저장소만 선택
3. **Permissions → Repository permissions → Actions: Read and write** 설정 후 토큰 복사

### 4. cron-job.org 스케줄 2개 등록
- **URL (공통):** `https://api.github.com/repos/본인아이디/저장소이름/actions/workflows/stock_alert.yml/dispatches`
- **Method (공통):** `POST`
- **Headers (공통):**
  - `Accept`: `application/vnd.github+json`
  - `Authorization`: `Bearer 복사한_GitHub_토큰`
  - `Content-Type`: `application/json`

| Cronjob | Time zone | 실행 시간 (월~금) | Request body |
| :--- | :--- | :--- | :--- |
| **KR Envelope Alert** | `Asia/Seoul` | 예: `09:30, 11:30, 13:30, 15:10` | `{"ref":"main","inputs":{"market":"kr"}}` |
| **US Envelope Alert** | `America/New_York` | 예: `10:00, 12:30, 15:30` | `{"ref":"main","inputs":{"market":"us"}}` |

*(참고: 기본 브랜치가 `main`이 아닌 경우 `"ref"` 값을 본인 브랜치명으로 바꾸세요.)*
