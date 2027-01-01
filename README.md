# 🤖 DART Stock Bot (Smart Auto-Notifier)

대한민국 주식시장(KOSPI, KOSDAQ)에 상장된 **모든 기업의 실적 발표**를 실시간으로 감시하고, **Slack으로 알림**을 보내주는 자동화 봇입니다.
GitHub Actions를 통해 서버 없이 **100% 무료**로 구동되며, 불필요한 조회를 최소화한 **'스마트 스캔'** 방식으로 단 10초 만에 분석을 마칩니다.

## DAILY UPDATE FILE LOCATOIN 업뎃파일
- financial_db.csv

## ✨ 주요 기능 (Key Features)

* **⚡ 초고속 스마트 스캔**: 3,700개 기업을 전수조사하지 않고, DART 서버에 **"오늘 올라온 공시 목록"**만 요청하여 API 사용량을 획기적으로 절약합니다. (실행 시간 약 10초)
* **📢 Slack 실시간 알림**: 새로운 실적 공시(매출액, 영업이익, 당기순이익)가 뜨면 즉시 슬랙으로 메시지를 보냅니다.
* **📉 전분기 대비 증감(YoY/QoQ) 자동 계산**: 단순 수치뿐만 아니라, 직전 기간 대비 얼마가 올랐는지 `(+30억)`, `(-5억)` 형태로 직관적으로 보여줍니다.
* **💾 데이터 자동 축적**: 한 번 알림을 보낸 공시는 `financial_db.csv` 파일에 자동 저장되어 중복 알림을 방지합니다.
* **⏰ 완전 자동화**: 평일 아침/저녁 지정된 시간에 봇이 알아서 깨어나 공시를 확인하고 퇴근합니다.

## 🛠️ 사용된 기술 (Tech Stack)

* **Language**: Python 3.9+
* **Libraries**: `OpenDartReader`, `pandas`, `requests`
* **Infrastructure**: GitHub Actions (Scheduled Cron Job)
* **Data Source**: 금융감독원 DART API

## 🚀 설치 및 설정 방법 (Setup)

### 1. 필수 준비물
* **DART API 키**: [DART Open API](https://opendart.fss.or.kr/)에서 발급 (무료)
* **Slack Webhook URL**: Slack 채널 설정에서 'Incoming Webhook' 생성

### 2. GitHub Secrets 설정
보안을 위해 API 키는 코드에 직접 적지 않고 GitHub Secrets에 저장합니다.
1.  GitHub 저장소 상단 메뉴 **Settings** 클릭
2.  왼쪽 메뉴 **Secrets and variables** > **Actions** 클릭
3.  **New repository secret** 버튼 클릭 후 아래 2개 추가:
    * Name: `DART_API_KEY` / Value: (본인의 DART API 키)
    * Name: `SLACK_WEBHOOK_URL` / Value: (본인의 슬랙 웹훅 URL)

### 3. 작동 시간 변경 (옵션)
`.github/workflows/dart_update.yml` 파일에서 `cron` 시간을 수정하여 원하는 시간에 실행할 수 있습니다.
(기본 설정: 한국 시간 기준 오전/오후 주기적 실행)

## 📂 파일 구조 (File Structure)

```text
📦 stock-bot
 ┣ 📂 .github/workflows
 ┃ ┗ 📜 dart_update.yml    # 봇 자동 실행 스케줄러 (GitHub Actions)
 ┣ 📜 main.py              # 핵심 로직 (공시 조회 및 알림 발송)
 ┣ 📜 financial_db.csv     # 발송 내역 저장소 (중복 방지용 DB)
 ┗ 📜 README.md            # 프로젝트 설명서

## 📐 데이터 규칙 (2027-01-01 수집기 패치 이후)

- **기본키**: `(corp_code, year, quarter)`. 사명은 corp_code 별 최신 분기 사명으로 통일. 마지막 열 `rcept_no` 는 마지막으로 처리한 공시 접수번호.
- **Slack 알림 dedupe**: `(corp_code, year, quarter, rcept_no)` — 이미 처리한 공시(기재정정 포함)는 재수집·재알림하지 않음(저장된 rcept_no 와 같으면 스킵). 같은 분기라도 새 rcept_no 의 정정이면 값이 실제로 바뀐 경우에만 `[정정]` 알림.
- **손익(매출액·영업이익·순이익)**: 모든 분기가 **단독 분기** 금액.
  - 1Q~3Q: XBRL `thstrm_amount`(3개월). 0/누락이면 누적(`thstrm_add_amount`) − 선행 분기 합으로 보정.
  - 4Q(사업보고서): `연간 − (1Q+2Q+3Q)`. 1~3Q 중 하나라도 0/누락이면 차감하지 않고 연간값 보존(`flag_missing_prior_q`).
- **영업현금흐름(CF)**: 1Q~3Q는 연초부터의 **누적(YTD)**, 4Q는 연간. (대시보드에서 직전 분기와 차감해 단독 분기로 표시)
- **계정 매칭**: `account_id` 우선(`ifrs-full_Revenue`, `dart_OperatingIncomeLoss`, `ifrs-full_ProfitLoss`, `ifrs-full_CashFlowsFromUsedInOperatingActivities`) → 계정명 완전일치 → 부분일치(제외어 필터).
- **수주잔고**: 수집 소스 없음(기존 값 승계). 값이 없으면 `0.0` 대신 빈칸(NaN).
- **적재 전 검증 게이트**: `|값| ≥ 1e15`(1,000조) 행은 단위 오류로 차단(NaN) + Slack 경고, 직전 4분기 중앙값 대비 100배 급등·음수 매출은 경고 로그, 분기 매출 0.0 비율 10% 초과 시 파이프라인 경고. Upsert 가드(신규 0.0이 기존 >0 값을 덮어쓰지 않음).
- **진단 모드**: `START_DATE="VERIFY:00642541-2026-11012;..."` 로 실행하면 수집 없이 해당 회사·연도·보고서를 새 파서로 분석한 값만 출력.
- **병렬 조회**: `FORCE_OVERWRITE=true` 백필은 DART 조회를 4스레드 병렬로 받고(`PARALLEL_WORKERS`, 기본 4) 적용·검증·저장은 반드시 원래 순서대로 한다.
- **동시 실행 가드**: 두 겹으로 막는다. ① 워크플로 `concurrency` 그룹(`dart-update-main`, `cancel-in-progress: false`) — 같은 워크플로는 한 번에 하나만 실행하고 겹치면 줄을 세운다. ② `main.py` 시작 시 GitHub Actions API로 다른 실행이 `in_progress/queued`인지 확인해 있으면 이번 실행을 건너뛴다. (워크플로의 `git pull --rebase -X ours`가 동시 푸시 충돌에서 백필 결과를 덮어쓰는 사고 방지)
