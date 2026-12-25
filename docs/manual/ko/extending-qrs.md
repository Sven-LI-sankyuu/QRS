# 확장 개발

각 명세를 구현하고 검사를 통과하면 새 규칙, 데이터, 엔진과 알림 채널에도 조회와 분석 화면을 쓸 수 있습니다.

## 전략과 팩터 플러그인

패키지나 작업 공간 소스를 선택합니다.

### Python 패키지

`workspaces/examples/` 에 두 가지 실행 예제가 있습니다.

- `workspaces/examples/custom_strategy_plugin/` 은 전략, Pydantic 매개변수와 메타데이터를 제공합니다.
- `workspaces/examples/custom_factor_plugin/` 은 `available_at` 과 의미를 가진 팩터를 등록합니다.

설치 후 `qrs.plugins` 로 탐색합니다. 실험과 함께 코드 해시와 의존성 버전을 고정합니다.

### 작업 공간과 로컬 확장

연구 코드는 `workspaces/local/` 에 두고 `qrs workspace register <kind> <name>` 과 `qrs workspace retire <kind> <name> <version>` 을 씁니다. 폐기하면 현재 참조를 제거하고 고정 기록과 실행 사실은 남깁니다. 전용 통신, 사용자 엔진과 기관 브로커 어댑터는 `workspaces/local/extensions/<purpose>/` 에서 명시적으로 선택해 실험이나 배포 버전과 함께 고정합니다.

## 공급원 추가

공개 규약은 `backend/src/qrs/data/sources/` 에, 로컬 설정과 전용 공급원은 작업 공간에 둡니다.

1. `DataFeed` 이름을 `<provider>.<topic>.<frequency>[.<adjustment>]` (예시 `alpaca.us_equity.1d.split`)로 정하고 제공자, 유형, 주기, 통화, 조정, 범위와 시계를 정의합니다.
2. 수집이나 변환으로 시각, 종목, 필수 숫자 열과 실제 `available_at` 을 맞춥니다. 직접 연결과 프록시에 공통 전송 계층을 씁니다.
3. `data/assets/feed_merge.py` 로 정의, 중복, 일정과 이용 시각을 확인해 한 번에 게시합니다. 충돌과 원래 분할을 남깁니다.
4. 필요하면 `configs/data/feed-schedules.yaml` 에 일정과 의존성을 선언합니다. `qrs data feeds`, `qrs data doctor` 와 [데이터](/data)에서 범위와 표본을 확인합니다.

## 백테스트 엔진 추가

먼저 VN.py의 기존 기능을 확인합니다. MT5나 사용자 테스터는 **Canonical Backtest Bundle v1.1** 로 대조와 분석에 참여합니다.

### 파일 구성

| 파일 | 요건 | 내용 |
| --- | --- | --- |
| `raw/` | 필수 | 원본 보고서, 체결, 계좌 기록과 대응 가격. 인증 정보와 로컬 절대 경로 제외 |
| `bundle_meta.json` | 필수 | `schema_version: "1.1"`, `engine_id`, `strategy_id`, 설정, 날짜, `coverage_status`, 단일 시계(`utc` / `server_clock`), 시작 자금, 통화 정밀도, `cost_model`, `performance`, `evidence_tier`, `capabilities`, `native_metrics`, 각 파일의 SHA-256 |
| `trades.parquet` | 필수 | 청산 거래나 체결. `gross_pnl`, 비용과 `net_pnl` 분리. 미상 비용은 null로 두고 `unknown_cost_reasons` 에 이유 기록 |
| `daily_equity.parquet` | 일별 순자산이 완전할 때 | `initial_capital` 기준 고정 일정 순서의 `session_date`, `as_of`, `cash`, `equity`, `unrealized_pnl` |
| `daily_positions.parquet` / `weights.parquet` / `orders.parquet` / `cash_events.parquet` / `reference_prices.parquet` | 제공 기능별 | `capabilities` 에 제공 표를 `true` 로 선언하고 `daily_positions` 의 미실현 손익 합계를 일별 `unrealized_pnl` 과 대조 |

### 두 가지 인수 검사

- `qrs run verify-bundle` 과 `qrs-backtest-ingest` 로 통화 최소 단위 정수 기준 네 단계를 대조합니다. 회계 등식, 고유 합계와 틱 최대 낙폭이 마감 최대 낙폭 이상인지 등의 경계를 확인합니다.
- `compare_engine_bundles.py` 로 단일 종목의 마찰 유무를 비교해 체결가, 수수료와 이월 비용 차이를 분석합니다.

## 알림 채널 추가

`backend/src/qrs/notifications/` 에서 작업합니다.

1. `notifications/adapters/` 의 `feishu.py` 와 `webhook.py` 를 따라 `contracts.py` 이벤트를 표시하고 실제 접수 결과를 반환합니다.
2. 작업 공간 시간과 실제 발생 시점을 쓰고 요약과 펼칠 수 있는 기술 정보를 나눕니다.
3. `notifications/router.py` 에 등록하고 전이는 `incidents.py`, 중복 방지는 `store.py` 를 씁니다. `qrs notifications preview-routes`, `qrs notifications preview --event-file EVENT.json --output OUTPUT`, `qrs notifications status` / `list` 로 경로, 표시와 대기열을 확인합니다.

## 결과 확인

임시 코드와 출력은 `temp/test_new_engine/` 처럼 `temp/` 안에 둡니다. 실제 JSON, Parquet과 렌더링을 확인합니다. 입력 부족, 미지원 설정과 호환 불가 기준은 명시적으로 실패시킵니다.

다음은 [개발 지침](/docs/frontend-and-skills)입니다.
