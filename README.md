# Finance Jarvis

한국투자증권(KIS) 국내 계좌와 메리츠증권 미국 계좌를 관리하는 개인용 자동매매 시스템이다. FastAPI가 계좌별로 매매 판단과 주문을 처리하고, Streamlit에서 잔고와 체결 내역을 확인한다.

[장중 점검](#장중-점검) | [설치와 실행](#설치와-실행) | [익절 기준](#익절-기준) | [백테스트](#백테스트) | [운영과 안전장치](#운영과-안전장치)

## 장중 점검

**정규장에는 5분마다 보유 종목의 익절 조건을 검사하고 30분마다 전체 매매 판단을 실행한다.** 두 일정이 겹치면 정기 판단이 익절 검사도 맡는다. 추가 검사에는 LLM 호출, 신규 매수, 리밸런싱이 없다. 증권사 시세와 잔고 API는 사용한다.

### 계좌별 구성

2026-12-23 운영 설정 기준이다. 세 계좌 모두 `PROFIT_FAST_SCAN=True`다. 새 설치의 코드 기본값은 `False`다.

| 프로필 | 시장 / 통화 | 설정 파일 | API / 화면 포트 | 익절 관련 설정 |
|---|---|---|---|---|
| `isa` | KIS 국내 ISA / KRW | `.env.isa` | `8800` / `8501` | 추세 이탈 시 수익 보호, 익절 후 재매수 보류, 적립식 |
| `real` | KIS 국내 일반 / KRW | `.env.real` | `8801` / `8502` | 추세 이탈 시 수익 보호, 익절 후 재매수 보류 |
| `meritz` | 메리츠 미국 / USD | `.env.meritz` | `8803` / `8504` | Core 65 / SGOV 35, 배당 반영, 익절 지정가 하한 |

[계좌 마스터 허브](http://127.0.0.1:8500)에서 전체 계좌를 확인할 수 있다. 만료된 `mock` 프로필은 운영 목록에서 제거했다. 계좌마다 `data/jarvis_<profile>.db`와 별도 엔진을 쓴다.

### 주문 없이 상태 확인

```bash
uv run python scripts/manage_profile.py status
uv run python scripts/manage_profile.py intel-status
```

세 계좌의 실행 상태와 주문 보류 사유만 보려면 아래 명령을 사용한다. 계좌번호는 출력하지 않는다.

```bash
python3 - <<'PY'
import json
from urllib.request import urlopen

def read_engine(port, endpoint):
    with urlopen(f"http://127.0.0.1:{port}/engine/{endpoint}", timeout=5) as response:
        return json.load(response)

for port in (8800, 8801, 8803):
    try:
        state = read_engine(port, "status")
        config = read_engine(port, "config")
        ledger = read_engine(port, "ledger")
    except (OSError, ValueError) as error:
        print(port, error)
        continue
    print(state["profile_name"], {
        "running": state["engine_running"],
        "kill": state["kill_switch_active"],
        "manual_resume": state["manual_resume_required"],
        "fast_scan": config["profit_protection"]["fast_scan"],
        "ledger": ledger["health"],
        "holds": [(h["symbol"], h["reason"]) for h in ledger["holds"]],
    })
PY
```

`fast_scan`은 설정값이다. 실제 완료 시각과 오류 건수는 정규장에 엔진 로그로 확인한다. 정기 판단이 맡은 회차에는 별도 5분 검사 로그가 없다. `heartbeat_age_sec`는 30분 정기 판단 기준이다.

```bash
# 계좌에 맞게 real, isa, meritz 중 선택
profile=real
tmux capture-pane -p -J -S -500 -t "engine-$profile" | grep -E '5분 익절 점검 완료|추가 익절 점검 실패' | tail -10
```

### 수익 중인데 매도되지 않을 때

| 확인할 항목 | 판단 방법 |
|---|---|
| 엔진 상태 | `running=True`, `kill=False`, `manual_resume=False`와 해당 시장 정규장 여부를 확인한다. |
| 고점과 현재가 | [익절 기준](#익절-기준)에 따라 고점이 활성화 기준을 넘었고, 현재가가 익절선까지 하락했는지 확인한다. |
| 매도 가능 여부 | 매도 가능 수량, 수동 처분 지정, 미확정 주문, 국내 VI와 비용 차감 후 예상 수익을 확인한다. |
| 원장 보류 | `health=ok`여도 `holds`가 남을 수 있다. `ORDER`는 주문 대조, `POSITION`은 잔고 대조 사유를 확인한다. |
| 접수와 체결 | `SUBMITTED`는 접수, `PARTIALLY_FILLED`는 부분 체결, `FILLED`는 체결 완료다. `UNKNOWN`이면 재주문 전에 증권사 내역을 대조한다. |

매매 로그와 증권사 체결 내역을 함께 확인한다. 실시간 통보와 일별 조회의 수량이 같아도 금액이 다르면 해당 종목의 자동 주문이 보류될 수 있다. [주문 원장 점검 절차](ORDER_LEDGER.md)에 따라 원본 체결액과 잔고를 확인한다.

## 설치와 실행

### 처음 설치할 때

Python 3.12 이상과 [uv](https://docs.astral.sh/uv/)가 필요하다. 여러 프로필을 함께 관리할 때는 `tmux`도 설치한다. 저장소 루트에서 실행한다.

```bash
uv sync
# 새 계좌 설정 파일만 생성한다. 기존 파일은 유지한다.
for profile in isa real meritz; do
    test -e ".env.$profile" || cp .env.template ".env.$profile"
done
```

필요한 프로필만 만들려면 위 목록에서 사용하지 않는 이름을 뺀다. [설정 템플릿](.env.template)은 KIS 모의 모드와 국내 전용을 기본으로 한다. 복사한 파일에서 계좌별 값을 수정한다. 메리츠용 항목은 주석을 해제해 설정한다.

| 항목 | KIS 국내 | 메리츠 미국 |
|---|---|---|
| 계좌 선택 | `BROKER=kis`, `DOMESTIC_ONLY=True` | `BROKER=meritz`, `DOMESTIC_ONLY=False` |
| 인증 | `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCOUNT_NO`, 체결 통보용 `KIS_HTS_ID` | `MERITZ_APP_KEY`, `MERITZ_APP_SECRET` |
| 주문 전송 설정 | `IS_MOCK=True`는 KIS 모의 서버 사용 | `SHADOW_MODE=True`는 가상 체결 기록 |
| 실주문 활성화 | `IS_MOCK=False`와 `I_UNDERSTAND_REAL_MONEY_RISK=True` | `SHADOW_MODE=False`와 `I_UNDERSTAND_REAL_MONEY_RISK=True` |

> 메리츠의 `SHADOW_MODE` 코드 기본값은 `False`다. 실주문 없이 확인할 때는 `.env.meritz`에 `SHADOW_MODE=True`를 명시한다. 가상 체결과 실거래 기록이 섞이지 않도록 DB를 분리한다.

- 프로필은 `JARVIS_PROFILE`, `.active_profile` 순으로 선택한다. 선택한 프로필 파일이 없으면 일반적으로 `.env`를 읽는다. 삭제된 `mock` 프로필은 실계좌 설정으로 넘어가지 않도록 시작을 차단한다.
- `GEMINI_API_KEY`는 뉴스 분석과 AI 제안에 사용한다. 로컬 LLM 라우터는 `uv sync --extra open-jev`로 설치한다. 알림은 `TELEGRAM_BOT_TOKEN`과 `TELEGRAM_CHAT_ID`로 설정한다.
- 키와 계좌번호는 로컬 설정 파일에만 둔다. 설정값과 기본값은 [core/config.py](core/config.py)에서 확인할 수 있다.

### 5분 검사 설정

운영 구성과 같은 검사 방식을 쓰려면 아래 값을 각 프로필 파일에 넣는다. 같은 키가 이미 있으면 값을 수정한다.

```dotenv
# .env.real, .env.isa, .env.meritz 공통
PROFIT_FAST_SCAN=True

# .env.real, .env.isa 추가 항목
PROFIT_TREND_LOCK=True
PROFIT_REBUY_PAUSE=True
```

메리츠의 전략과 비중 관리는 [미국장 설정](#미국-core-65--sgov-35)에서 확인한다.

### 프로필 실행

**`start`, `restart`, `start-all`은 매매 루프 시작도 요청한다.** 실주문 설정과 대상 계좌를 확인한 뒤 필요한 명령만 실행한다. 수동 재개 대기 상태에서는 해당 계좌 화면에서 직접 재개한다.

| 목적 | 명령 |
|---|---|
| 공유 뉴스와 리포트 수집 시작 | `uv run python scripts/manage_profile.py intel-start` |
| 계좌 마스터 허브 시작 | `uv run python scripts/manage_profile.py master` |
| 한 계좌 시작 | `uv run python scripts/manage_profile.py start isa` |
| 설정 변경 후 해당 계좌 재시작 | `uv run python scripts/manage_profile.py restart meritz` |
| 한 계좌의 API와 화면 종료 | `uv run python scripts/manage_profile.py stop real` |
| 공유 수집기와 전체 프로필 시작 | `uv run python scripts/manage_profile.py start-all` |

`.env.<profile>` 변경 후 해당 프로필을 재시작하고 [장중 점검](#장중-점검)에서 반영 여부를 확인한다. `switch`는 기본 프로필을 바꾸면서 해당 파일을 `.env`로 복사한다.

<details>
<summary>단일 계좌 직접 실행과 기존 서비스 스크립트</summary>

아래는 ISA 예시다. 이미 같은 포트가 사용 중이면 중복 실행하지 않는다. 각 명령을 별도 터미널에서 실행하고 매매 루프는 계좌 화면에서 시작한다.

```bash
JARVIS_PROFILE=isa uv run uvicorn api.main:app --host 127.0.0.1 --port 8800
JARVIS_PROFILE=isa uv run streamlit run app.py --server.address 127.0.0.1 --server.port 8501
```

[기존 서비스 스크립트](scripts/service.sh)는 `8800`과 `8501`을 사용한다. **`./scripts/service.sh start`는 엔진 시작뿐 아니라 AI 리밸런싱 스케줄러와 자동 승인(`auto_apply=true`) 활성화도 요청한다.**

</details>

### 대시보드

| 화면 | 주요 기능 |
|---|---|
| 계좌 마스터 허브 | 계좌별 실행 상태, 긴급정지, 통화별 자산과 손익 |
| 계좌 성과 및 복기 | 체결, 매매 달력, 차트, 리밸런싱 이력, 배당 |
| KIS 자동매매 / 메리츠 해외 자동매매 | 엔진 제어, 원장 보류, 목표 비중, AI 제안 승인, 매매 로그 |
| AI 인사이트 / 글로벌 인사이트 | 리포트, 뉴스, 종목 발굴 결과 |
| 전략 백테스트 | 국내 스윙, 미국 Core 65 / SGOV 35 및 과거 전략 비교 |
| 미래전략실 | 거시 지표, 이벤트, 시장 위험과 정책 브리핑 |

[메뉴 구성](app.py)에 따라 KIS 해외 기능을 켜면 미국장 시그널 룸도 표시된다.

### 미래전략실 계좌 검토

계좌별 `.env.<profile>`에서 아래 표시 기능을 따로 켠다. [계좌 검토](core/war_room/review.py)는 화면을 열 때 두 DB를 읽기 전용으로 조회한다. 추가 LLM 호출, 알림 발송, 자동 승인, 주문 변경은 없다.

| 설정 | 화면에 반영하는 정보 |
|---|---|
| `WAR_ROOM_REVIEW_ENABLED` | 최신 브리핑으로 현재 목표와 최근 대기 제안 검토, Core/SGOV 목표 |
| `WAR_ROOM_HOLDINGS_ALERT_ENABLED` | 구조적 쇼크에 연결된 보유 및 편입 목표 종목 |
| `WAR_ROOM_EXPOSURE_ALERT_ENABLED` | 비방어 목표 비중과 DEFCON 기준 초과분 |
| `WAR_ROOM_DISCOVERY_NOTES_ENABLED` | 국내 발굴 후보의 섹터 근거와 가상 점수 |

`WAR_ROOM_INTEGRATION_MODE=shadow`일 때 `WAR_ROOM_FEATURE_MODES`의 기능별 값은 `shadow` 또는 `off`다. 생략한 키는 Shadow를 유지한다. [설정 예시](.env.template)를 참고한다. 기존 `context`와 `guarded`는 일괄 실전 모드이며 이 필터를 적용하지 않는다. 표시 설정은 대시보드, 가상 개입 수집 설정은 엔진이 시작할 때 읽는다.

미래전략실 성적표에서 계좌별 만기와 제외 사유를 확인한다. 가격 신호는 발생 7일 후, 거시 예측은 30일과 90일 후 첫 거시 수집 시점에 채점한다. 정보성 기록에는 채점 만기가 없다. 수집 실패 시 다음 수집으로 넘어갈 수 있다.

원장에는 체결 전 신호도 남는다. 화면은 계좌, 종목, 기록 시각 ±5초로 단일 결정을 찾아 체결이 연결된 신호만 집계한다. 매수 수량이 같거나 거시 이벤트 시각이 검증되지 않은 기록은 제외한다. 적중률은 신호 이후 가격 방향을 나타내며 실제 손익을 계산하지 않는다.

## 익절 기준

[매매 엔진](core/engine.py)은 손절과 익절을 일반 매매 신호보다 먼저 평가한다. **5분 추가 검사에서는 익절 주문만 새로 낼 수 있다.** 정기 매매와 별도로 국내 실시간 급락 이벤트도 청산 조건을 재평가할 수 있다.

| 계좌별 옵션 | 기능 |
|---|---|
| `PROFIT_FAST_SCAN=True` | 정규장 5분 검사, 장중 고점 보완, 익절 전 거래비용 확인 |
| `PROFIT_TREND_LOCK=True` | 국내 비상승 추세에서 고점 수익률이 3% 이상이면 고점 이익의 35%를 익절선 하한으로 적용 |
| `PROFIT_REBUY_PAUSE=True` | 추적 익절 체결 후 다음 거래일까지 같은 종목의 자동 재매수 보류 |
| `PROFIT_RATCHET=True` | 동일한 보유 구간에서 이전에 저장한 익절선 유지. 현재 세 프로필에서 꺼져 있다. |

옵션은 각각 독립적이다. 국내 프로필의 `PROFIT_TREND_LOCK`과 `PROFIT_REBUY_PAUSE`는 메리츠에서 꺼져 있다. [고점과 수익 보호 계산](core/profit_protection.py)은 브로커 시세와 체결 시각을 사용한다.

국내 `PROFIT_TREND_LOCK`을 켜면 기존 보유분에 추가 매수할 때 현재가와 주문 지정가로 부분 체결별 예상 평단을 계산한다. 같은 현재가에서 익절이 발동하는 최초 수량 직전까지 매수를 제한한다. 첫 1주부터 충돌하면 주문을 보류하고 판단 로그에 `profit_add_limit`을 남긴다.

### 고점과 거래비용

| 구분 | 국내 KIS | 미국 메리츠 |
|---|---|---|
| 고점 갱신 | 전일부터 보유한 종목은 당일 고가와 저장 고점을 비교 | 뉴욕 거래일과 일치하는 당일 일봉 고가를 사용 |
| 당일 진입 / 일부 매도 | 진입 또는 분할 익절이 일어난 분을 제외하고 최근 1분봉 최대 30개와 현재가를 확인 | 진입 또는 일부 매도 후 완성된 뉴욕 정규장 1분봉과 현재가를 확인. 당일 일봉이 없을 때도 분봉 사용 |
| 비용 확인 | 매수 1호가에서 왕복 수수료와 일반 주식 매도세를 뺀 예상 수익이 양수일 때 시장가 매도 | 왕복 수수료 차감 후 예상 수익이 양수인 최저 호가를 익절 지정가 하한으로 적용 |
| 체결 위험 | 호가 변동에 따라 실제 체결가가 달라질 수 있음 | 지정가에 도달하지 않으면 일부 또는 전량 미체결 가능 |

비용은 `BACKTEST_DEFAULT_FEE_PCT`와 국내 일반 주식의 `BACKTEST_DEFAULT_TAX_PCT`로 추정한다. 정확한 순손익은 증권사 정산 내역에서 확인한다. 고가 조회가 실패하면 현재가로 평가하므로 검사 사이의 고점을 놓칠 수 있다.

### 국내 스윙과 ISA

- **익절 활성화**는 고점 수익률이 기본 `1.5 × ATR%`에 도달했을 때다. 기본 하락 폭은 `2.5 × ATR%`를 3~12%로 제한한다. 상승 추세에서는 기준을 넓히고 비상승 추세에서는 고점 수익률에 따라 수익 보호선을 높인다.
- **매도 수량**은 상승 추세이거나 목표 비중이 남아 있으면 기본 50%, 그 외에는 전량이다. 분할 수량은 소수점을 버리되 최소 1주라서 1주만 보유하면 전량 매도한다.
- **일반 계좌 손절**은 평단 대비 기본 −6%에서 전량 매도하고 5일간 재진입을 제한한다. ISA 또는 `ACCUMULATION_MODE=True`에서는 기계적 손절을 끈다.
- **스윙 판단**은 일봉 25%, 30분봉 45%, 수급 15%, 밸류에이션 15%를 기본 가중치로 쓴다. 악재 뉴스와 시장 위험은 신규 매수를 제한할 수 있다.

**익절선 계산 예시** — 평단 100, 고점 104이고 상승 추세가 아니라면 `PROFIT_TREND_LOCK`의 보호선은 `100 + (104 − 100) × 0.35 = 101.40`이다. 다른 익절선이 더 높으면 높은 쪽을 쓴다. 현재가가 평단보다 높고 익절선 이하일 때 비용과 주문 가능 여부를 확인한다.

세부 계산은 [청산 규칙](core/exit_guard.py)과 [스윙 판단](core/signal_engine.py)을 참고한다.

### 미국 Core 65 / SGOV 35

메리츠는 USD 기준으로 평가한다. 아래 비중은 전략 예산이며 실제 보유 비중은 리밸런싱과 위험 한도에 따라 달라진다.

| 구분 | 기본 예산 | 청산 규칙 |
|---|---:|---|
| 코어 | 65% | 고점 수익률이 `5.5 × ATR%`와 25% 중 큰 값 이상이면 추적 시작. 기본 하락 폭은 `4.5 × ATR%`를 8~20%로 제한. 현재 수익률이 5%를 초과해야 익절 가능 |
| Income ETF | 0% | 신규 편입과 매수를 차단한다. 기존 보유분의 매도 보호 규칙은 유지한다. |
| SGOV | 최소 35% | 종목별 상한을 넘는 금액과 수동 제외한 비중을 받는다. 추적 익절에서 제외한다. |

- 코어는 상승 추세이거나 목표 비중이 남아 있으면 기본 15%를 분할 매도한다. 청산 주문은 기본적으로 직전가보다 2% 낮은 지정가를 사용하고 익절 주문에만 비용 하한을 적용한다.
- 메리츠에서 `US_CORE_SGOV_ENABLED=True`, `US_THREE_SLEEVE_ENABLED=False`, `US_MANAGED_ALLOCATION=True`와 예산 0.65/0/0.35를 함께 설정한다. 정기 리밸런싱은 **30거래일**이며 국면 전환 시에도 목표를 점검한다.
- 발굴한 종목은 본주로 편입한다. 1주를 살 수 없으면 건너뛴다. 수동 편입 시 후보 목록 밖 신규 티커는 주식 여부를 확인한다. `GET /engine/config`의 `us_strategy_mode`가 `us_core_sgov`인지 확인한다. 과거 국면과 갱신 시각은 기존 DB 키로 이어받는다.
- 코어 종목별 상한은 `US_CORE_POSITION_CAP`과 `MAX_POSITION_PCT` 중 작은 값이다. 운영 설정은 35%다. 비중 초과로 인한 매도와 추적 익절은 매도 사유가 다르다.
- 정기 비중 갱신은 양수 목표가 있는 종목만 재배분한다. 매도 대기 종목은 목표 0%를 유지한다. Core를 전부 제외하면 SGOV 목표가 100%가 된다.
- 배포 후 `GET /engine/status`에서 엔진 상태를 확인한다. `POST /us-market/rebalance/optimize-sortino`에 `{"apply_immediately": false, "top_k": 2}`를 보내면 실제 목표를 변경하지 않고 새 전략의 계산값을 확인할 수 있다. 계산값을 `GET /portfolio/weights`와 비교한다.

[미국장 전략](core/us_market/strategy.py) | [비중 관리](core/us_market/allocation.py) | [정규장과 단축장 판정](core/utils/us_calendar.py)

## 백테스트

메리츠의 **전략 백테스트 → 미국장 Core 65 / SGOV 35**는 SGOV를 필수로 포함한다. 현재 Core와 종목 구성이 일치하면 저장된 기준 비중을 사용하고 그 외에는 균등 배분한다. 일봉 모의실험은 배당 원천징수 15%를 가정한다. [비중 비교 코드](scripts/backtest_core_sgov.py)는 2026-12-25 기준 종목을 사후 고정했다. 3-Sleeve는 과거 비교용이다. [CLI](scripts/run_backtest.py) 자동 감지에서 미국 종목만 지정하면 `us_adaptive`가 선택된다.

2023-12-26~2026-12-24 일봉, 초기자금 4,000 USD에서 65/35는 Sortino 2.346, 누적 수익률 +79.66%, MDD −14.13%를 기록했다. Core 66~95%를 1%p 간격으로 비교했으며 세 지표를 동시에 개선한 조합은 없었다. 현재 종목을 사후에 고정한 모의실험이다. [비교 재현 코드](scripts/backtest_core_sgov.py)

```bash
uv run python -m scripts.backtest_core_sgov --download
```

```bash
# 국내 스윙
uv run python scripts/run_backtest.py --profile real --symbols 005930,000660,017670 --start 2025-01-01 --end 2026-09-30 --benchmark 360750

# 미국 Regime-Adaptive Dual-Sortino
uv run python scripts/run_backtest.py --profile meritz --symbols WMT,NVDA,SCHD,AMZN,CHPY,NVDY,SGOV --start 2024-01-01 --end 2026-11-27 --benchmark SPY --cash 100000
```

### 기존 일봉 백테스트 결과

아래 표는 2023-11-27부터 2026-11-27까지의 과거 시뮬레이션 기록이다. 종목과 비중은 실험 당시 기준이다. **일봉만으로는 5분 검사에서 포착한 고점, 장중 주문 시각, 실제 체결 성과를 검증할 수 없다.**

#### 국내 스윙과 추세 필터

- 국내 실험 조건은 `2023-11-27 ~ 2026-11-27` (3년, 초기자본 `10,000,000원`, 수수료 `0.015%`, 매도세 `0.18%`, 슬리피지 `0.05%`, 순수 일봉 기준 시뮬레이션)

| 포트폴리오 / 벤치마크 | 누적 수익률 | CAGR | MDD | Sharpe | Sortino | 승률 / 손익비 |
|---|---:|---:|---:|---:|---:|---|
| KODEX 200 (`069500`) | +129.07% | +33.34% | -50.70% | 0.82 | - | - |
| TIGER 미국S&P500 (`360750`) | +63.68% | +18.65% | -19.32% | 0.93 | - | - |
| **국내 대표 대형주 5종목 균등** | **+323.68%** | **+64.62%** | **-22.29%** | **1.74** | **2.33** | **71.6% / 8.47** |
| 당시 국내 9종목 (목표비중) | +50.05% | +15.02% | -17.63% | 0.61 | 0.78 | 63.6% / 1.82 |

*대표 대형주 5종목은 `005930`(삼성전자), `000660`(SK하이닉스), `005380`(현대차), `017670`(SK텔레콤), `006800`(미래에셋증권)이다. 당시 국내 9종목은 `251970`, `068270`, `365780`, `028050`, `454780`, `463250`, `034230`, `323410`, `376300`이다.*

이 구간에서 대형주 5종목의 MDD는 −22.29%, KODEX 200은 −50.70%였다. 국내 9종목의 누적 수익률은 +50.05%로 종목 구성에 따라 결과가 달랐다.

#### 과거 미국 3-Sleeve

당시 메리츠 전략의 14종목(`WMT`, `NVDA`, `SCHD`, `OZEM`, `AMZN`, `ANT`, `QDTY`, `TSLW`, `CHPY`, `NVDY`, `AMZY`, `SDTY`, `YANT`, `SGOV`)을 대상으로 **3년 순수 달러(USD) 기준 백테스트**를 수행했다.

- 미국 실험 기간은 `2023-11-27 ~ 2026-11-27` (3년, 초기자본 `$100,000`, 수수료 `0.015%`, 슬리피지 `0.05%`, 정수 1주 체결)
- 환율 개입 없이 달러로만 계산했으며, 종가 체결과 배당락일 현금 배당 재투자를 가정했다. 신규 상장 종목은 상장 후 지표 계산에 필요한 표본이 쌓인 뒤 편입했다.
- 전체 3년을 전반기 1.5년(In-Sample, `2023-11-27 ~ 2025-05-27`)과 후반기 1.5년(Out-of-Sample, `2025-05-27 ~ 2026-11-27`)으로 분리하고, 리밸런싱 주기를 10~30거래일로 바꿔 안정성을 확인했다.

#### 미국 세전 결과

| 전략 | 총수익률 | CAGR | MDD | Sharpe | Sortino | 배당수익률 | 실현수익률 | 평가손익률 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| VOO (배당 재투자) | +66.36% | +18.54% | -18.67% | 0.92 | 0.89 | +5.17% | 0.00% | +61.19% |
| QQQ (배당 재투자) | +69.93% | +19.39% | -22.74% | 0.74 | 0.71 | +2.32% | 0.00% | +67.62% |
| 기존 Dual-Sortino Top-1 | +184.16% | +41.77% | -16.23% | 1.39 | 1.49 | +26.70% | +150.06% | +7.40% |
| 기존 Live Meritz (단일 트레일링) | +99.42% | +25.95% | -13.77% | 1.56 | 1.62 | +20.11% | +69.95% | +9.36% |
| **3-Sleeve (User Core 65/30/5)** | **+126.14%** | **+31.35%** | **-15.59%** | **1.72** | **1.72** | **+35.72%** | **+13.15%** | **+77.27%** |
| 3-Sleeve (50/50 분산 코어 대안) | +115.65% | +29.28% | -15.91% | 1.65 | 1.65 | +33.62% | +16.24% | +65.79% |

#### 미국 배당 원천징수 15% 가정과 IS/OOS 검증

| 구분 (`$100,000` 배당 원천징수 반영) | 3년 총수익률 | MDD | Sharpe | 배당% | 실현% | 평가% | IS (전반 1.5년) | OOS (후반 1.5년) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| VOO (DRIP) | +65.45% | -18.69% | 0.91 | +4.38% | 0.00% | +61.07% | +32.3% | +25.0% |
| QQQ (DRIP) | +69.64% | -22.73% | 0.74 | +1.97% | 0.00% | +67.67% | +35.0% | +25.5% |
| **3-Sleeve (User Core)** | **+116.89%** | **-15.28%** | **1.63** | **+30.23%** | **+12.05%** | **+74.60%** | **+68.1%** | **+29.6%** |
| 3-Sleeve (50/50 분산 코어) | +111.49% | -16.08% | 1.60 | +27.59% | +16.31% | +67.59% | +65.4% | +27.1% |

`$10,000` 소액 계좌(정수 1주 단위)로 같은 배당 원천징수 가정의 테스트를 돌렸을 때도 `3-Sleeve (User Core)`는 총수익률 `+112.44%`, MDD `-15.04%`, Sharpe `1.59`를 기록했다.

이 실험에서는 WMT 비중이 전체의 약 51.5%였다. 현재 메리츠의 코어 종목별 상한과 다른 조건이므로 운영 성과와 직접 비교할 때는 비중 설정을 함께 확인한다.

## 운영과 안전장치

### 정지와 재개

| 조작 | 동작 |
|---|---|
| 일반 정지 `POST /engine/stop` | 매매 루프를 멈춘다. 기존 미체결 주문은 유지한다. API가 살아 있으면 주문 원장 대조는 계속된다. |
| 긴급정지 `POST /engine/kill` | 신규 주문을 막고 **수동 주문을 포함한 미체결 주문 취소**를 시도한다. 취소 실패 또는 잔여 주문이 있으면 증권사에서 확인한다. |
| 긴급정지 해제 `POST /engine/clear-kill-switch` | 긴급정지 플래그를 수동으로 해제한다. 매매 재개는 별도로 실행한다. |

- **주문 대조** — 기동 시 미확정 주문과 실잔고를 동기화한다. [주문 전송 검사](core/order_safety.py)는 실주문 설정, 엔진 상태, 시장 개장 여부, 중복 전송과 원장 보류를 확인한다. 계좌를 교체하면 별도 DB를 지정한다.
- **손실 한도** — 기본 일일 한도는 총자산의 3%, 일반 재주문 간격은 30분이다. 손절과 추적 익절은 일반 주문의 쿨다운과 손실 한도보다 먼저 평가한다.
- **연결 상태** — 웹소켓 사용 시 연결이 끊기고 최근 메시지도 없으면 신규 재량 주문을 제한한다. 메시지 유효 시간은 기본 120초다. 웹소켓을 끈 ISA는 REST 대조를 사용한다.
- **자동 긴급정지** — 국내 감시 종목의 35% 이상이 동시에 VI 또는 거래정지 상태이거나 60초 내 주문 거부가 3회 이상이면 발동한다. 계좌별 `data/engine_<profile>.lock`은 중복 실행을 막는다.
- **AI 제안** — 기본 상한은 회전율 20%, 종목별 비중 변화 10%p, 편입과 제외 각각 2종목이다. [검증 규칙](core/ai_rebalance_guard.py)을 벗어난 제안은 반려한다. 주간 LLM 비용 한도는 `LLM_WEEKLY_COST_USD_LIMIT`로 설정하며 기본값은 $1.50이다.

### 국내 AI 편출 승인과 매매 복기

목표 비중을 0%로 낮추는 AI 제안은 승인 직전에 엔진 주문과 KIS 미체결 내역, 보유 수량, 평단, 기존 비중을 다시 확인한다.

- **승인 보류** — 주문 상태가 불명확하거나 보유 정보가 달라지면 제안 전체를 `BLOCKED`로 기록하고 기존 비중을 유지한다. 일부만 승인할 수 없다.
- **재평가** — 수동 승인 시에는 충돌 사유를 확인한 뒤 새 제안을 요청한다. 자동 승인과 스케줄러가 켜져 있으면 다음 점검 때 한 번 재평가한다.
- **승인 직후** — 이전 비중으로 계산한 일반 주문과 정리 작업을 건너뛴다. 증권사 조회 이후 외부에서 낸 주문은 별도로 확인해야 한다.

<details>
<summary>국내 매도와 재진입 시나리오 비교</summary>

**KIS 자동매매 → 매매 로그 → 국장 매도·재진입 섀도 비교 → 최근 비교 내역 불러오기** 또는 `GET /decisions/kr-sell-shadow?limit=50`에서 확인한다. 기본값은 `KR_SELL_SHADOW_ENABLED=True`다. 실제 주문은 변경하지 않으며 손절, 수동 정리, 밴드 초과 매도는 제외한다.

| 상황 | 비교 기준 |
|---|---|
| 목표 비중 미달, 평단 아래에서 스윙 매도 | 당일 1시간 이내 직전 판단도 점수 0.5 이상의 매도였거나, 일봉과 분봉 및 수급이 모두 매도이고 강도가 0.65 이상이면 유지. 그 밖에는 일봉 매수 시 절반만 매도하고 나머지 경우에는 전량 보류 |
| 당일 또는 직전 거래일에 손실 매도 후 재진입 | 첫 분할 재매수를 보류했을 때의 차이와 왕복 비용 비교 |
| AI 편출 | 후보 교체는 1거래일, 종목 수 조정은 3거래일 유예. 투자 근거 훼손, 위험 축소, 분류 누락은 즉시 매도 유지 |

비교액은 체결 평균가와 해당 거래일 종가 기준의 원화 추정치다. 양수면 기다리는 편이 유리했다. 미체결, 미도래, 일봉 누락은 빈칸이다. 5일 최대 불리한 차이는 종가 기준이며 교체 후보가 하나면 같은 금액을 당일 종가에 재투자한 결과도 표시한다.

유예 만기와 재매수 비용은 `BACKTEST_DEFAULT_FEE_PCT`로 추정하고 세금과 슬리피지는 제외한다. 이후 잔고와 주문을 다시 계산하지 않으므로 비교액을 계좌 손익으로 합산할 수 없다.

KIS 엔진이 실행 중이고 긴급정지가 꺼져 있으면 16시부터 다음 날 08시 전까지 한국 시간 기준으로 한 번에 한 종목씩 일봉을 보충한다. `META_LABELING_MODE=shadow`에서는 편입 종목과 벤치마크의 최대 540일 구간을 조회한다. 표본이 부족하면 메타 모델의 판단을 유보한다.

</details>

### 코드와 테스트

| 경로 | 역할 |
|---|---|
| [app.py](app.py), [dashboard.py](dashboard.py), [pages/](pages/), [ui/](ui/) | 화면 라우팅, 성과 분석, 엔진 제어, 전략 백테스트 |
| [api/main.py](api/main.py), [core/engine.py](core/engine.py) | API, 30분 정기 판단과 5분 익절 검사 |
| [core/risk.py](core/risk.py), [core/reconciliation.py](core/reconciliation.py), [core/ledger/](core/ledger/) | 위험 한도, 주문 대조, 보류와 재검사 |
| [core/portfolio_scheduler.py](core/portfolio_scheduler.py), [core/portfolio_agent.py](core/portfolio_agent.py) | 리밸런싱 일정과 목표 비중 제안 |
| [core/intel/](core/intel/), [core/war_room/](core/war_room/) | 계좌 간 공유 뉴스와 리포트, 거시 지표, 시장 이벤트 |
| [core/us_market/](core/us_market/), [core/backtest/](core/backtest/) | 미국장 전략과 백테스트 엔진 |
| [scripts/](scripts/), [tests/](tests/) | 운영 명령과 회귀 테스트 |

```bash
# 계좌 관리와 국내외 익절 검사
uv run pytest -q tests/test_profile_manager.py tests/test_profit_protection.py tests/test_us_profit_scan.py

# 전체 테스트
uv run pytest -q
```

### 자주 보는 오류

| 증상 | 점검 |
|---|---|
| `EGW00133` | KIS 접근 토큰 발급 제한이다. 기존 토큰 캐시와 다른 프로세스의 발급 여부를 확인한다. |
| `EGW00201` / `EGW00215` | KIS 호출 한도 초과다. 조회 재시도 이후에도 오류가 반복되는지 로그를 확인한다. |
| API 연결 실패 | `uv run python scripts/manage_profile.py status`로 대상 프로필과 포트를 확인한다. |
| `hold` 또는 `UNKNOWN` | [주문 원장](ORDER_LEDGER.md)과 증권사 주문번호, 누적 체결 수량, 금액을 대조한다. |

### 면책 조항

개인 연구와 자동화 실험용 프로젝트다. 특정 종목의 매매를 권유하지 않으며 백테스트 결과는 미래 수익을 보장하지 않는다. 실계좌 운용에 따른 손실 책임은 사용자에게 있다.
