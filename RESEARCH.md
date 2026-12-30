# Finance Jarvis 계좌 감사와 Shadow 연구

**운영 계좌 반영은 별도 승인 대상이다.** 연구 CLI는 원본을 읽기 전용으로 열고 SQLite backup으로 만든 임시 DB에서만 migration과 명세 대조를 수행한다. 결과는 별도 `research.db`와 로컬 파일에 쓴다. 실주문과 모델 배포 기능은 없다.

|계좌|결제 통화|세션|Benchmark|초과수익 Label|
|---|---|---|---|---|
|real|KRW|서울|069500|5 거래일|
|isa|KRW|서울|069500|20 거래일|
|meritz|USD|뉴욕|SPY 65% + SGOV 35%, SPY 별도 비교|20 거래일|

- 거래, NAV, 입출금, 모델, MDD, 손익은 계좌별로 계산한다. 동일 시장의 국내 종가는 가격 진단에 상호 보완할 수 있다. 자산과 현금은 합치지 않는다.
- 연구 경로에는 환율 조회, 원화 환산, 계좌 합산 수익률이 없다. 기존 소비자용 `get_present_balance_krw`는 명시적 호출에만 남겨뒀다.
- 실계좌 실행 환경을 건드리지 않고 LightGBM까지 시험하려면 별도 환경에 `research` extra를 설치한다. Ridge는 기본 환경에서 실행된다.

## ISA 월간 ETF 실전 적용

2026-12-29 11:42 KST에 ISA의 목표 비중을 변경했다. 전환 당시 신규 주문과 강제 청산은 없었다.

|ETF|코드|목표|
|---|---|---:|
|TIGER 미국S&P500|360750|12.5%|
|[KODEX 미국S&P500](https://m.samsungfund.com/etf/product/view.do?id=2ETFE4)|379800|12.5%|
|KODEX 미국나스닥100|379810|10%|
|PLUS 고배당주|161510|25%|
|[KODEX 고배당주](https://www.samsungfund.com/etf/product/view.do?id=2ETF96)|279530|25%|
|현금||15%|

### 비중 선정과 OOS

- 종목별 매수 한도 30%, 미국 내 S&P500과 Nasdaq100 비율 5대 2를 고정했다. S&P500과 국내 고배당은 각각 두 ETF에 균등 배분했다. 미국 25~80%를 5%p 간격으로 비교했다.
- 2022년부터 직전 연말까지의 Calmar를 일시투자와 월 10만원 적립에서 각각 구하고 산술평균으로 순위를 매겼다. 초기 526,900원, 월초 납입, 정수 수량, 매매 편도 6.5bp, 무이자 현금, 만기 세금 제외를 가정했다.
- 각 검증 연도는 같은 초기 현금에서 다시 시작한다. 아래 연도별 결과를 연속 운용 실적으로 해석하지 않는다. 2026년은 비중 선정에서 제외했다. 이전 연구에서 일부 ETF의 2026년 성과를 이미 관찰했으므로 완전한 미관측 표본은 아니다.

|OOS 연도|직전까지 선정한 미국 / 국내 / 현금 비중|일시투자 TWR|월 적립 TWR|월 적립 MDD|
|---|---|---:|---:|---:|
|2023|25 / 60 / 15|14.94%|14.80%|−4.22%|
|2024|45 / 40 / 15|26.69%|26.74%|−7.05%|
|2025|50 / 35 / 15|24.15%|24.99%|−12.03%|
|2026년 12월 28일까지|35 / 50 / 15|6.94%|7.49%|−18.00%|

2022~2025년 평균 Calmar는 미국 35%가 1.349로 최고였다. 미국 40%도 1.335로 격차가 작다.
2026년 두 시나리오 평균 TWR은 미국 30%가 8.45%로 최고였고 미국 35%는 7.22%였다. 검증 연도 성과로 비중을 재선정하지 않았다.

### 운영과 재현

- ISA DB의 `engine_state.isa_monthly_etf_v1` 값이 1일 때만 월간 전략이 작동한다. AI 자동 비중 변경과 기존 개별주 추가 매수를 중지한다. 기존 4종목은 익절 감시를 유지한다. 신규 자금이 없으면 실제 보유 비중은 목표와 장기간 다를 수 있다.
- 매월 첫 거래일에 전월 말 종가로 목표 수량을 산정한다. 시뮬레이션은 시가 체결을 가정한다. 실전은 15시 전까지 30분 주기마다 한 종목씩 최우선 호가 지정가를 사용한다. 종목별 월 1회 주문 시도, 미체결 재주문 없음. 현금 확보 계획, 주문 대조 보류, 목표 불일치 시 ETF 주문을 보류한다.
- `GET /engine/config`의 `isa_monthly_etf`, `GET /portfolio/weights`, `GET /engine/ledger`로 확인한다. 되돌릴 때는 매매를 정지하고 미체결을 대조한 뒤 기존 목표와 모드, 스케줄러 설정을 함께 복구한다. 과거 백업으로 체결 원장을 덮어쓰지 않는다.
- `JARVIS_PROFILE=isa .venv/bin/python -m scripts.isa_walk_forward`로 재현한다. 캐시가 없으면 `--download`를 추가한다. 결과는 `data/isa_growth_20261228/walk_forward/`의 `fit.csv`, `oos.csv`, `grid.csv`, `sensitivity.csv`에 저장한다. 연구 CLI에는 운영 반영 기능이 없다.

## 이전 ISA 장기 성장 Backtest (미국 70% 고정안)

**2026-12-28 기준 실전 전환 보류.** 성장안의 CAGR은 고배당 ETF보다 3.47%p 낮고 MDD는 7.10%p 작았다.
사전에 정한 조건은 고배당 ETF 대비 CAGR 우위, MDD 동등 이상, 최근 2년 누적 수익 양수다. 세 조건 중 두 개를 통과했다.

|2022-01-03 ~ 2026-12-28, 1,219 거래일|누적|CAGR|MDD|2025년 이후 누적|
|---|---:|---:|---:|---:|
|성장안|77.14%|12.15%|−17.43%|21.77%|
|PLUS 고배당주 85%|106.16%|15.62%|−24.53%|53.31%|
|현재 4종목 목표 비중|49.36%|8.38%|−18.44%|59.21%|
|KODEX 200 100%|116.47%|16.75%|−49.97%|149.95%|

- 성장안은 TIGER 미국S&P500 50%, KODEX 미국나스닥100 20%, PLUS 고배당주 15%, 무이자 현금 15%다. 초기 526,900원, 전월 마지막 종가로 정수 목표 수량을 계산하고 다음 거래일 시가에서 매도 후 현금 한도 내 매수한다.
- 현재 4종목은 맥쿼리인프라 30%, LG유플러스 20%, 삼성E&A 18%, 한국전력 17%로 매월 맞춘 가상 포트폴리오다. 사후 선정 편향이 있으며 기존 엔진의 과거 실적을 재현하지 않는다. 각 기간은 현금에서 다시 시작한다.
- 시작 월을 바꾼 36개월 구간 25개 중 성장안이 고배당 ETF의 CAGR을 앞선 구간은 7개다. 구간이 겹치므로 독립 표본이나 OOS로 해석할 수 없다.
- 점진 전환은 첫 거래 직전 위 4종목을 보유했다고 가정하고 매도하지 않는다. 다음 달부터 월 10만원씩 59회 납입하고 배당과 가용 현금으로 ETF를 매수했다. 납입액 642.69만원 기준 최종 평가액은 성장안 930.31만원, 고배당 ETF 1,015.78만원이다. 입금은 일초 외부 흐름으로 처리해 TWR에서 제외했다.
- KIS 비수정 일봉에 Yahoo Finance 분배금을 별도로 더한다. [TIGER 분배금 공시](https://kind.krx.co.kr/external/2022/07/27/000229/20220727000668/68659.htm)와 [KODEX 200 분배 이력](https://etf-lab.kr/069500)으로 2022년 누락과 중복을 보정했다. 분배락일에 미수금을 인식하고 5거래일 뒤 장 마감에 현금으로 처리한다.
- 편도 수수료와 Slippage 합계 6.5bp, 기존 4종목 매도세 일괄 18bp를 가정했다. ISA 만기 세금, 실제 분배금 지급 지연, 미체결은 반영하지 않았다. 현금 15%는 주문 시점 목표이며 체결 이후 시세에 따라 달라진다.

캐시가 없을 때만 `--download`를 붙여 KIS 일봉과 공개 분배 내역을 조회한다. 이 CLI는 주문과 운영 설정을 변경하지 않는다.

```bash
JARVIS_PROFILE=isa .venv/bin/python -m scripts.backtest_isa_growth
.venv/bin/python -m pytest -q tests/test_isa_growth.py
```

결과는 `data/isa_growth_20261228/` 아래 `comparison.html`, `summary.csv`, `rolling36.csv`와 시나리오별 거래 및 일별 평가 CSV에 저장한다.

## P0 / 복구와 성과 기준

```bash
.venv/bin/python scripts/reconstruct_ledger.py \
  --db /tmp/meritz-copy.db --market overseas --repair-meritz-day 20261228
```

기본 동작은 메모리 사본에서 두 번 복구 후 결과를 비교하는 dry-run이다. 쓰기 검증은 정지된 독립 사본 경로에만 `--apply --confirm-target`을 붙인다. WAL이 열려 있으면 SQLite backup으로 복제한다.

1. 원본 페이지 완결성, SHA-256, USD, NASD, `.OQ`, 동일 거래일 주문번호, 단일 intent, 방향, 수량, WS 체결 원금과 position 차이를 검증한다.
2. 조건이 맞는 주문만 기존 intent와 연결한다. 해당 alias와 실제 종목의 position 보류, 해당 일자의 주문 보류를 한 transaction에서 처리한다. 하나라도 충돌하면 모두 rollback한다.
3. 체결은 추가하지 않는다. 변경일 이후 기존 감사 판정은 폐기한다. 재검증에는 `core.ledger.reconcile.audit_eod_bidirectional`을 사용한다. 주문 감사 결과와 성과 확정은 별개다.

### 마감 증빙과 CSV

배포 후 non-mock 엔진에서 원장 기능이 켜져 있으면 거래소 마감 15분 후부터 2시간 이내에 당일 잔고를 조회한다. 당일 종목 평가액, settled cash, NAV와의 차액을 분리한다. 이전 날짜에 현재 잔고를 채우지 않는다.

- 메리츠 거래내역은 연속 페이지 종료까지 조회한다. USD, 거래일, 분류를 명확히 확인할 수 있는 건도 명세 대조 전까지 미확인이다. 모호한 외화 거래는 검토 목록에 남긴다.
- KIS 과거 입출금과 과거 마감 NAV는 자동 완전성을 보장할 수 없다. 누락 기간에는 계좌별 증권사 명세가 필요하다. 수집 이후 프로그램을 다시 시작해도 과거 자료가 자동 생성되지는 않는다.
- CSV 디렉터리에 UTF-8 `real.csv`, `isa.csv`, `meritz.csv`를 둔다. CLI 실행 때마다 지정한다. 아래 숫자는 입력 형식 예시다.

```csv
date,type,amount,holdings,cash,currency,flows_complete,reference
2026-11-30,NAV,100,80,20,USD,1,
2026-12-01,NAV,160,85,75,USD,1,
2026-12-01,DEPOSIT,50,,,USD,,deposit-1
2026-12-01,DIVIDEND,5,,,USD,,dividend-1
```

- 직전 거래일부터 매 거래일 NAV를 넣는다. `flows_complete=1`은 이전 마감 이후의 휴일을 포함해 외부 입출금 전부를 대조했을 때만 지정한다. 외부 입출금이 없던 날도 확인이 필요하다.
- 거래 금액은 절댓값으로 입력한다. `DEPOSIT/WITHDRAWAL`만 외부 흐름으로 반영한다. `DIVIDEND/INTEREST/FEE/TAX`는 내부 성과다. 거래별 reference는 계좌 내에서 고유해야 한다. 메리츠 API와 대조할 때는 같은 `YYYYMMDD/거래일련번호`를 쓴다.
- 일별 수익률은 `(NAV_t - 외부순유입_t) / NAV_{t-1} - 1`이다. 일말 입출금 가정이다. NAV나 흐름 증빙이 빠지면 TWR, MDD와 net P&L을 비운다. 원장과 마감 대조도 통과해야 VERIFIED를 부여한다.

## 연구 실행

```bash
.venv/bin/python scripts/research.py --start 2026-12-01 --end 2026-12-28 --december-audit
.venv/bin/python scripts/research.py --profile real --start 2026-12-01 --end 2026-12-28 \
  --statements ./statements --mode intraday --output ./data/research-intraday
```

- 기본값은 세 계좌, daily Replay, `--data data`, `--output data/research`다. 종료일은 계좌별 마지막 마감 거래일로 제한한다. `--december-audit`은 2026년 12월 ISA의 추정 보정 1건을 가격 진단에만 추가한다. 명세를 대신할 수 없다.
- 기본 비용은 편도 수수료 1.5 bp, slippage 5 bp, 국내 일반주 매도세 18 bp라는 연구 가정이다. 실제 적용 요율은 검증 전이다. `--costs rates.json`에 계좌별 소수 단위를 지정할 수 있다. 예시는 `{"real":{"fee":0.00015,"slippage":0.0005,"tax":0.0018}}`이다.
- 전용 DB에 실행 결과와 forward returns를 저장한다. 계좌별 디렉터리에 `report.md`, `report.json`, 종목별 `pnl.csv`, 지연 기록 `delayed.csv`, `observations.csv`, `factors.csv`, `models.csv`, `daily.csv`, `trades.csv`를 남긴다. 재현용 입력과 코드 hash는 JSON에 포함한다.
- 계좌 마스터와 전략 백테스트 화면은 마지막 저장 결과와 현재 보류 상태를 구분한다. `/analytics/twr`는 운영 DB 증빙만 읽는다. 명세를 임시 적용한 리포트는 `/analytics/data-quality`, `/research/experiments`, `/research/factors`, `/research/models`, `/research/attribution`에서 확인한다.

## P1 / 후보와 Factor

발굴 당시 후보, 탈락 사유, 공개 시각, 수집 시각과 종목별 OHLCV 버전을 기록한다. 마감 후 Benchmark, 보유 종목과 최근 후보 중 누락 종목을 분당 한 종목씩 보완한다. 날짜만 남은 과거 점수는 학습에서 제외한다.

- 계좌별 거래소 현지 날짜가 바뀌기 전까지 관측한 최신 후보와 일봉으로 다음 거래일 시가 진입을 평가한다. 1/5/20일 후 종가와 관측된 배당을 사용한다.
- 주식과 ETF를 분리하고 RS, 잔차 수익률, 거래량, 목표가 변화, 투자의견, 동일 회계기간 EPS, 뉴스 제목의 단어 중복도를 계산한다. 입력이 없으면 결측으로 유지한다.
- 횡단면 20개 이상에서 Rank IC, ICIR, 상하위 20% 비용 차감 spread, 최고 성과 종목 제외 효과, block bootstrap CI를 계산한다. 거래정지나 상장폐지로 빠진 가격은 별도 점검 대상이다.

## P2 / Meta-labeling

매수 결정을 신규, 추가, 재진입, ISA 분할매수로 나눈다. 종목과 진입 유형별로 하루 첫 결정을 쓴다. 15일 Triple Barrier와 계좌별 순초과수익 Label을 따로 학습한다.

- Ridge logistic과 선택적 LightGBM을 expanding window로 비교한다. 첫 60 거래일 이후 40일 단위 평가, Label 종료 후 horizon만큼 embargo, 과거 구간만으로 Platt calibration을 적용한다.
- 표본 부족 시 COLLECTING이다. AUC, Brier skill, calibration, 수락한 표본의 평균 순초과수익을 기록한다. 모형 검토 기준은 3개 이상 fold, OOS 관측일 120일 이상, AUC 0.52 초과와 양의 Brier skill이다.

## P3 / Replay와 검토

- Control은 당시 기록된 결정과 수량을 같은 비용으로 재생한다. 실제 체결 원장과 차이가 날 수 있다. daily는 다음 거래일 시가, intraday는 결정 시각보다 뒤에 시작한 첫 저장 봉을 사용한다. 미체결 수를 함께 본다.
- 초기 보유 유지, 진입 시점, 기록된 위험 배수, War Room 적용 전후, Ranking과 Ridge 결합을 비교한다. 신호 쌍이나 OOS 확률이 부족한 경로는 생략한다. 전체 LLM 판단과 주문장 체결을 재생하지 않는다.
- TrimPause, SwingPause, BuyHold, EntryThreshold는 가설 검증용이다. 강제 청산과 수동 이벤트는 전략 간 공통으로 처리한다. 진입 제한 실험에서 ISA 분할매수를 보호한다.
- `--record-shadow`는 동일 시작일과 설정으로 마감 당일 실행한다. 전 거래일에 먼저 등록한 경로의 당일 결과만 누적한다. 검증된 회계, 보류 0건, 양쪽 모두 당일 미체결 0건이 필요하다. 과거 일괄 실행에는 소급 점수를 주지 않는다.
- 검토 기준은 OOS 120일 이상, Shadow 60일 이상이다. 현재 구현은 검증된 전진 관측만 양쪽에 사용해 최소 120일이 필요하다. 비용 차감 후 Control 초과, MDD 악화 없음, 비용 2배와 종목별 제외에서도 양수, 세 구간 중 두 구간 이상 양수를 요구한다. 모델 결합 경로에는 P2 기준도 적용한다. REVIEW 이후 실계좌 적용은 별도 승인 대상이다.
