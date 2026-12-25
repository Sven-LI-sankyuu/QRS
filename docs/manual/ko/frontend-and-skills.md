# 개발 지침

개발 경계, 웹 빌드, 공통 구성 요소, 에이전트 스킬과 참고 자료를 설명합니다.

## 연구와 플랫폼 개발

- **연구**. 전략, 팩터, 비교와 계좌 설정은 `workspaces/local/` 에 둡니다. 연구 중 `backend/src/qrs/`, `frontend/` 와 `scripts/` 는 변경하지 않습니다.
- **플랫폼**. 모델, 조회, API와 구성 요소를 개인 전략, 계좌와 경로에서 분리합니다. `workspaces/examples/classic_channel/run.py` 같은 공개 합성 예제로 전 과정을 검증합니다.

`ruff format` 과 `ruff check` 를 실행합니다. Python 모듈, 클래스와 함수에 짧은 중국어 설명문을 붙입니다. TypeScript와 TSX는 공백 두 칸, 여러 줄과 작은 구성 요소를 쓰고 가능하면 OpenAPI에서 형식을 생성합니다.

## 프런트엔드 지침

처음에는 브라우저에 맞는 언어나 영어를 사용합니다. 설정 → 모양 → 언어에서 简体中文, 简体中文（中文优先）, English, 日本語, 한국어를 선택합니다. 영어 외에는 (Language)를 병기합니다. 중국어 우선은 반복되는 영문을 생략합니다. 일본어와 한국어 미번역 표시는 영어로 나옵니다. 같은 출처의 탭끼리 동기화합니다. 설명서는 네 언어로 장별 전환하고 두 중국어는 본문을 공유합니다. 연구 이름과 이력은 원문을 유지합니다.

개요와 데이터에서 같은 경보 창을 엽니다. 기본은 복구 지침 복사입니다. 개발자 의견을 선택하면 기존 이슈를 확인하고 필요할 때 식별 정보를 제거해 보고하도록 지시합니다. 브라우저는 복사만 하므로 에이전트에 붙여 넣습니다. 안내는 Esc로 건너뛰고 방향키로 이동합니다.

### 두 빌드

`frontend/` 는 `pnpm`, Vite, React 19, TypeScript, Tailwind CSS v4, TanStack Router와 TanStack Query를 씁니다. 두 빌드 모두 `docs/manual/` 을 읽습니다.

- `pnpm build` 는 로컬과 공개 열람용입니다. `GET /api/runtime-config` 로 접근 방식과 기능을 받습니다.
- `pnpm build:pages` 는 `/api` 요청 없는 정적 GitHub Pages를 만듭니다. 브랜드 화면과 세 열 독서를 공유하며 `basepath` 를 지원하고 페이지별 HTML을 생성합니다.

### 구성 요소와 배치

`vendor/next-shadcn-dashboard-starter` 와 `@base-ui/react` 기반의 `frontend/src/components/ui/` 를 씁니다.

| 용도 | 구성 요소 |
| --- | --- |
| 입력, 대화, 서랍, 배지, 옆 창, 도움말 | `@/components/ui/*`, 선택은 `ui/select` |
| 목록 | `@/components/data-table` 검색, 필터, 정렬, 쪽 이동 |
| 동급 화면 | `ViewTabs`, `TabsList variant="line"`, 투명 배경과 2px 밑줄 |
| 금융 및 통계 차트 | 순자산, 낙폭과 가격은 TradingView Lightweight Charts, 분포는 필요할 때 Apache ECharts 로드 |
| 공식 사이트와 문서 | `/about` 은 단색 도형, `/docs/*` 는 `react-markdown`, `remark-gfm` 과 지연 로드 Mermaid |

1. 개요(`/`)는 전략 연구, 팩터 연구, 배포와 기반 위에, 문서와 설정은 아래에 둡니다. `/settings` 에서 테마를 선택합니다. 밝기 모드 고정 전에는 시스템을 따릅니다.
2. `DataTable` 필터는 도구 모음에 둡니다. 전략과 팩터는 식별 열, 근거나 수식, 실험과 매개변수 정의를 공유하고 전략에는 배포도 표시합니다.
3. 분석은 짧은 식별 영역, 한 줄 핵심 지표, 동기화한 12열과 접힌 상세를 씁니다.
4. 제목, 단위, 열과 조작으로 의미를 전달합니다. 누락, 지연, 기준 차이와 오류를 표시하고 숫자는 `font-mono tabular-nums` 로 오른쪽 정렬합니다.

## 에이전트 스킬

`.agents/skills/` 의 `qrs-*` 는 플랫폼 필수 절차입니다. 연구에 따라 `research-*` 를 고릅니다.

| 분류 | 스킬 | 작업 | 검사 |
| --- | --- | --- | --- |
| 플랫폼 | `qrs-development` | 핵심, API, 웹 | 네 영역, 연구 경계, 데이터, 프로세스, 구성 요소 |
| 플랫폼 | `qrs-market-watch` | 배치, 관심 목록, 사용자 미리 보기 | 버전, 범위, 차트, 연구 전환 |
| 플랫폼 | `qrs-workflow` | 백테스트, 비교, 팩터 | 등록, 읽기 전용 `DataFeed`, 고정, 웹 목록 |
| 플랫폼 | `qrs-data` | 가져오기, 구성 이력, 진단 | 자산 계층, 통신, 의존성, `PITDataPanel`, `qrs data doctor` |
| 플랫폼 | `qrs-backtest-ingest` | MT5 등 외부 검증 | Canonical v1.1, 네 단계 대조, 목록 확인 |
| 플랫폼 | `qrs-deployment` | 모의, 실거래, `qrs ops` | `Release`, 전송 권한, 감독, 명세, 경보 |
| 연구 | `research-factor` | 설계, 표본 외 저하 | 인과성, 품질, 횡단면과 이벤트 검사, 중복 |
| 연구 | `research-futures-attribution` | 개별 선물, 연속 계약, CFD | 반년, 1년, 3년, 주간과 월간 수익, 국면, 낙폭 |

## 참고 문서

필드 정의와 규약은 공개 저장소에서 확인합니다.

- [원칙](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Principle.md)은 용어와 기여 경계를 설명합니다.
- [구조](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Architecture.md)는 모듈, 설정과 데이터 흐름을 설명합니다.
- [시작하기](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/GettingStarted.md)는 의존성, 합성 시험과 로컬 시작을 다룹니다.
- [데이터 공급](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md) · [백테스트 묶음](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BacktestEngineCanonical.md) · [전략 일치](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/StrategyCoreParity.md) · [팩터 연구](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/FactorResearch.md) · [브로커 배포](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BrokerDeployment.md) · [알림](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/Notifications.md).
