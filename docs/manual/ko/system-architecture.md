# 시스템 구조

개발에 필요한 계층, 영역, 어댑터, 작업 공간, 명령과 감독을 설명합니다.

## 계층과 데이터 흐름

Python 업무 서비스, HTTP 조회, React 화면과 감독 프로세스가 연동됩니다. 등록과 거래 제어는 명령줄(CLI)을 씁니다. 가동 서비스가 사실을 기록합니다. 실험 색인은 고정 산출물로 재구성할 수 있습니다. 배포의 `events.sqlite3` 는 원본 기록입니다. 원장과 감사 내역을 보관합니다. 로컬 화면은 시장 동향 배치 저장과 재현 가능한 결과의 제한 복원도 지원합니다.

```mermaid
flowchart TB
    CLI["qrs CLI<br/>등록, 제어, JSON 출력"] --> SVC["업무 서비스<br/>strategy · factor · experiment · deployment · data · brokers"]
    SVC --> DISK["영구 기록<br/>DataFeed 분할, Experiment 산출물, Deployment events.sqlite3"]
    DISK --> REG["SQLite Registry<br/>재구성 가능한 색인"]
    DISK --> QS["QueryService<br/>결과와 상태 열람"]
    REG --> QS
    QS --> CLI
    QS --> API["FastAPI 18999<br/>조회와 제한 복원"]
    API --> WEB["React + TanStack 16888<br/>로컬과 열람 전용 로그인이 같은 빌드 사용"]
    OPS["qrs ops supervise<br/>services.yaml + ops.db"] -.->|"등급별 감독"| API
    OPS -.->|"등급별 감독"| WEB
    OPS -.->|"등급별 감독"| WORKERS["maintenance · deployment_runtime · gateway · notifications"]
```

## 백엔드 영역과 기반

Python 3.13 의존성은 `uv` 로 관리합니다. 소스는 `backend/src/qrs/` 에 있습니다.

| 모듈 | 역할 |
| --- | --- |
| `contracts.py`, `config.py`, `io.py`, `plugins.py` | 공통 Pydantic 명세, 경로 해석, 파일 접근, 플러그인 탐색 |
| `workspace.py`, `workspace_git.py` | `qrs init`, 등록과 폐기(`register` / `retire`), 로컬 Git |
| `data/` | `assets/` 버전, `sources/` 제공자, `pipelines/` 병합과 일정, `quality/` 감사, `research/` 의 `PITDataPanel` 시점 조회 |
| `strategy/` | 정의, 등록, 합성, 기본 템플릿, 판단 변환 |
| `factor/` | 정의, 고전 수식, `library/catalogs/` 출처, Polars와 선택형 PyTorch CUDA 계산, `evaluation/` 통계 |
| `experiment/` | `definition/` 등록과 색인, `runs/` 상태, `backtest/engines/` VN.py와 MT5 연결, `artifacts/` 대조와 보관 단계 |
| `deployment/`, `brokers/` | `deployment/` 지속 운영, 불변 버전, 저장점과 복구. `brokers/` 계좌 명세, `simulated`, `ibkr`, Alpaca, MT5와 대조 |
| `analytics/`, `api/`, `cli/` | 성과와 원인 분석, `QueryService` 기반 FastAPI 조회, Typer CLI |
| `notifications/` | SQLite 발신함, 이벤트 명세, 작업 공간 경로, Feishu와 웹훅 연결, 독립 전송 |
| `storage/`, `ops/` | 내용 기반 소스 보관, SQLite 색인, 감독, 재시작 제한, 경보 |

표시할 `audit_state × eligibility` 와 `lifecycle × execution_gate × health` 는 서버에서 한 번 구성합니다. 목록의 행별 조회와 큰 상세 배열을 피합니다.

## 두 호환 계층과 작업 공간

### 전략, 백테스트와 배포

VN.py 템플릿, 과거 및 실시간 엔진을 재사용합니다. 자금 해제, 보유 한도, 보호와 마감 규칙을 포함한 입력, 판단, 상태와 피드백을 공유합니다. 실행마다 체결 출처와 최종 전송자는 각각 하나입니다. MT5 기본 테스터와 단말에도 등록, 고정과 네 단계 대조를 적용합니다.

### 배포와 브로커

- **사실 변환**. 잔고 기록, 체결, 명세와 이체를 로컬 계좌 기록으로 통일합니다. 확인한 이체는 성과 표시에서 제외하고 위험과 순자산에는 실제 자금을 씁니다.
- **지시 변환**. 표준 요청을 브로커 호출로 변환하고 배포와 함께 중단, 권한과 중복 방지를 적용합니다.

### 플랫폼과 작업 공간

전략, 팩터, 계획, 계좌 설정과 전용 어댑터는 독립 로컬 Git의 `workspaces/local/` 에, 사용자 엔진은 `workspaces/local/extensions/<purpose>/` 에 둡니다. 공식 명령과 공개 명세를 쓰고 핵심 코드나 공개 시험에서 사용자 구현을 가져오지 않습니다.

## CLI와 선택 의존성

### 명령 그룹

`qrs` 진입점은 `backend/src/qrs/cli/app.py` 입니다. 인수는 `qrs <command> --help` 로 확인합니다.

| 종류 | 예시 | 용도 |
| --- | --- | --- |
| `qrs init` | `--dir` / `--with-examples` / `--with-demo` | 설정, Git과 선택 예제 초기화 |
| `qrs workspace` | `register` / `retire` / `publish-view` | 작업 항목 등록, 폐기, 검토 후 게시 |
| `qrs source` / `qrs data` / `qrs universe` | `feeds` / `merge` / `import-feeds` / `audit` / `doctor` / `publish-factor-values` | 제공 기능, 네 가지 검사, 가져오기, 시점 종목군과 진단 |
| `qrs strategy` / `qrs factor` | `list` / `show` / `validate` / `show-run` | 정의, 인과성 검사, 팩터 결과 확인 |
| `qrs experiment` / `qrs run` | `register` / `register-batch` / `run` / `verify-bundle` / `ingest-bundle` | 고정, `full` 또는 `compact` 보관으로 실행, 외부 자료 대조 |
| `qrs execution` | `inspect` / `freeze` / `check` / `status` / `audit` / `replay` | 독립 모의 계좌, 고정된 배포 버전, 원주문 및 전략 콜백 대조 |
| `qrs deployment` / `qrs broker` | `create` / `prepare-release` / `set-state` / `halt` / `resume` / `view` | 모의 및 실거래 배포, 버전, 계좌 기록과 중단 관리 |
| `qrs storage` / `qrs registry` | `report` / `prune --tier warm\|cold` / `rehydrate` | 용량 보고, 재현 가능한 상세 정리, 복원 검증과 색인 재구성 |
| `qrs notifications` | `produce` / `status` / `list` / `preview` / `serve` | 이벤트 생성, 대기열과 접수 확인, 카드 미리 보기와 전송 |
| `qrs market-watch` / `qrs api` / `qrs ops` | `serve` / `supervise` / `status` / `up` / `down` / `restart` | 세 시장 갱신, 조회 제공과 서비스 감독 |

### 패키지

`qrs-sven` 을 설치합니다. 명령과 가져오기 이름은 `qrs` 입니다. 기본은 데이터, 오프라인 팩터와 로컬 모의입니다. `vnpy` 는 과거와 지속 거래, `ibkr` 는 VN.py와 IBKR, `data` 는 OpenBB, `research` 는 분석과 Polars, `ml` 은 LightGBM과 scikit-learn, `gpu` 는 PyTorch CUDA입니다. `full` 은 data, research, ibkr, ml을 포함합니다. GPU는 따로 설치합니다. 기능이 부족하면 오류가 납니다.

IBKR에 연결할 때는 `ibkr`와 `full` 모두 [공식 안내](https://www.interactivebrokers.com/docs/tws-api/doc/unique-configurations/updating-the-python-interpreter)에 따라 같은 환경에 `source/pythonclient`의 `ibapi`를 별도로 설치합니다. 릴리스를 고정하기 전에 가져오기와 버전을 확인합니다.

## 감독과 알림

`qrs ops supervise --config <services.yaml>` 을 씁니다. YAML에 인수 배열, 검사(`http`, `heartbeat`, `process`)와 로그 순환을 선언하고 상태는 `ops.db` 에 둡니다.

- `infra` 는 API, 웹, 유지 관리와 전송입니다. 종료 후 간격을 늘리고 연속 장애 시 재시작을 차단합니다.
- 기본 설정에서는 `trading_stateful` 서비스가 비정상 종료되면 감독 프로세스가 중단 명령을 실행하고 `crashed_locked` 상태로 전환합니다. 보유와 원장을 대조한 뒤 명시적으로 복구합니다.

독립 모의 계좌는 `trading_stateful`에 `reconcile_account`와 `account` 상태 검사를 명시할 수 있습니다. 감독 프로세스는 기존 계좌, 고정 버전, 원장을 사용해 `start … resume`만 실행합니다. 계좌 프로세스만 주문을 전송합니다. 원래 참조 번호로 미확정 주문을 대조한 후 전략 프로세스에 결과를 전달합니다. 거래 중단, 일시 정지, 모든 전송 차단과 사용한 한도는 재시작 후에도 유지됩니다. 화면과 알림은 확정된 기록을 읽습니다.

온전한 분봉을 만드는 연속 시세의 구독 자리를 확보하고 매수·매도 호가는 보호 수량이 부족한 종목에 우선 배정합니다. 전략은 판단 시점에 이용 가능한 정보를 씁니다. 계좌는 체결마다 보호 수량을 확인하며 다음 날 도착한 수수료도 체결 식별자로 대조합니다.

필요하면 `configs/notifications/settings.yaml` 을 켭니다. `produce` 가 업무 이벤트를 SQLite 발신함에 쓰고 별도 `serve` 가 전송합니다. 신규 배포는 기본값을 쓰며 `metadata.notifications` 로 개별 지정합니다.

다음은 [확장 개발](/docs/extending-qrs)입니다.
