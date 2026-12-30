<p align="center">
  🌐 <a href="../../README.md"><strong>🇨🇳 中文</strong></a> · <a href="README.en.md"><strong>🇺🇸 English</strong></a> · <a href="README.ja.md"><strong>🇯🇵 日本語</strong></a> · <strong>🇰🇷 한국어</strong>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="../assets/qrs-banner-light.svg" />
  <img src="../assets/qrs-banner-light.svg" alt="QRS · 나만의 Agent와 함께하는 퀀트 연구" width="100%" />
</picture>

<h1 align="center">QRS: 나만의 Agent와 함께하는 퀀트 연구</h1>

<p align="center">
  <strong>Coding Agent</strong>를 위해 구축된 오픈소스 로컬 퀀트 연구 작업 공간 · 얼리 프리뷰 (중 / 영 / 일 / 한 4개 언어 UI)
</p>

<p align="center">
  🌐 <a href="https://qrs.sven-li.com/en/"><strong>공식 사이트</strong></a> ·
  📖 <a href="https://qrs.sven-li.com/docs/tldr/?lang=en-US"><strong>문서</strong></a> ·
  📦 <a href="https://qrs.sven-li.com/docs/data-sources/?lang=en-US"><strong>데이터 소스</strong></a> ·
  <a href="https://raw.githubusercontent.com/Sven-LI-sankyuu/QRS/main/docs/assets/qrs-teaser-en-20s.webp"><strong>20초 데모</strong></a> ·
  🤝 <a href="../../CONTRIBUTING.md"><strong>기여 가이드</strong></a>
</p>

<p align="center">
  <img src="../assets/qrs-teaser-en-20s.webp" alt="QRS 20초 제품 핵심 미리보기: 데이터 연동, 인기 지표 검증, 캔들 차트로 거래 복기, 장중 낙폭 비교(공개 샘플)" width="100%" />
</p>

---

## 한 문장으로 시작하기

평소 사용하는 Coding Agent(**Claude Code**, **Codex**, **DeepSeek Harness**, **WorkBuddy**, **Cursor**, **Windsurf**, **OpenCode**, **Antigravity**)에 아래 문장을 그대로 보내세요:

```text
https://github.com/Sven-LI-sankyuu/QRS 를 로컬에 배포하고,
내장 합성 예제를 실행한 뒤 웹 인터페이스를 띄워 실험 결과를 확인할 수 있게 해 주세요.
```

내장 오프라인 합성 예제는 API 키나 브로커 인증 정보 없이 팩터 평가, VN.py 백테스트, 로컬 모의 배포까지 전체 흐름을 실행합니다. 전략 코드, 보유 데이터, 브로커 키는 모두 로컬 독립 작업 공간에만 보관됩니다.

> **궁금한 점은 AI에게 바로 물어보세요**: 공식 사이트 `https://qrs.sven-li.com` 또는 저장소 `https://github.com/Sven-LI-sankyuu/QRS`를 ChatGPT, Claude, DeepSeek, WorkBuddy에 그대로 넣고 질문하세요.

[DeepSeek Harness 연구 플러그인](../../integrations/deepseek-harness/README.md)을 사용할 때는 설치 경로 밖에 작업 공간을 만들고 업데이트 후에도 그대로 사용하세요.

---

## QRS로 할 수 있는 일

- **시장 동향**에서 차트를 1개, 2개 또는 4개로 나눠 종목과 시간 단위별 흐름을 비교하세요. 관심 종목과 화면 구성을 저장하고, 눈에 띄는 움직임이 있으면 표시 기간과 지표 설정을 복사해 Agent에게 분석을 요청할 수 있습니다.
- **눈에 띈 전략과 인기 지표, 내 Agent로 바로 검증**: TradingView 인기 지표나 매매 아이디어를 미래 참조 방지 검증이 적용된 Python 코드로 변환해 몇 분 만에 표본 외·수수료 반영 성과를 확인합니다.
- **TradingView 기반 캔들·지표 복기 경험**: TradingView Lightweight Charts 기반으로 전체 화면 집중 모드, 3단 패널 비율 조절, 장중·종가 낙폭 비교를 지원합니다. 주문 시점에 고정된 실제 채널 값을 캔들에 그대로 표시하고 체결 클릭 시 매매 근거를 바로 확인합니다.
- **지표·팩터 연구를 한곳에서**: 369개 공개 공식([논문](https://arxiv.org/abs/1601.00991) 기반 재현 **Alpha101**, **Alpha158**, **FactorMiner**)과 기본 팩터를 내장했습니다. 분위별 누적 순자산, 양방향 회전율, 롤링 Rank IC를 한 화면에서 비교하며 Polars, LightGBM / scikit-learn, PyTorch CUDA 가속도 선택할 수 있습니다.
- **무료·저비용 멀티마켓 데이터 체계**: 퀀트 연구에서 가장 번거로운 데이터 수집·정합성 검증·미래 참조 방지를 한 번에 해결합니다. 합성 예제, 공개 일봉, Binance 히스토리 아카이브, 보유 CSV / Parquet는 키 없이 바로 시작하고 SEC 공시, FRED 거시 지표, Alpaca·Massive 미국 주식 분봉 및 종목 마스터, MT5 가져오기, IBKR로 단계 확장합니다. 4단계 감사와 소스별 프록시 제어 지원([데이터 소스 및 설정](https://qrs.sven-li.com/docs/data-sources/?lang=en-US)).
- **백테스트부터 모의·실거래 관찰까지 100% 로컬**: **VN.py** 프레임워크를 기본 재사용하고 **MT5** 외부 백테스트 번들 대조도 지원합니다. Feishu / Webhook 알림을 갖추었으며 배포 웹 화면은 읽기 전용(주문 기본 꺼짐)을 유지합니다.

---

## 웹 화면 미리보기

<p align="center">
  <img src="../assets/preview-backtest.png" alt="QRS 단일 종목 캔들 복기 대시보드(공개 샘플)" width="100%" />
  <br />
  <sub>단일 종목 캔들 복기: 주문 시점 고정 채널, 매매 마커, 매매 근거, 수익률·낙폭 이중 차트(공개 샘플)</sub>
</p>

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-portfolio.png" alt="QRS 다중 자산 4시간봉 포트폴리오 복기(공개 샘플)" width="100%" />
      <sub>다중 자산 4h 로테이션: 종목 추이 비교, 원클릭 캔들 드릴다운 및 장중 최대 낙폭</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-factor.png" alt="QRS 2단 컴팩트 팩터 연구 대시보드(공개 샘플)" width="100%" />
      <sub>팩터 연구 대시보드: 후보 랭킹, 분위별 누적 순자산, 비용 차감 비교 및 롤링 Rank IC</sub>
    </td>
  </tr>
</table>

<p align="right"><sub>참고: <a href="../assets/preview-docs.png">매뉴얼 리더 미리보기</a></sub></p>

---

## 활용 프롬프트 예시

```text
# TradingView 인기 지표 검증
TradingView의 SuperTrend와 Squeeze Momentum을 미래 참조 방지 Python 팩터로 변환해,
미국 주식 표본 외 구간에서 수수료·슬리피지 반영 성과와 주요 낙폭을 보여 주세요.
```

```text
# 통제된 표본 외 전략 비교
이중 이동평균 전략에 변동성 필터를 추가하고 기존 실험과 비교해 주세요.
2018~2022년으로 설정하고 2023년 이후를 표본 외로 두어,
거래 비용을 반영한 최대 낙폭과 양방향 회전율을 비교합니다.
```

```text
# 주문 권한을 끈 상태로 모의 계좌 지속 관찰
검증한 추세 전략을 모의 계좌에 연결해 두고,
우선 주문 권한은 끈 상태로 동기화와 체결 기록을 확인하겠습니다.
```

<details>
<summary>더 많은 프롬프트 예시 보기 (빠른 테스트 / 팩터 평가 / Excel 가져오기 / 독립 HTML 리포트)</summary>

- **빠른 테스트**: `SPY 일봉으로 이중 이동평균 교차 전략을 백테스트하고 전체 성과와 최대 낙폭 원인을 요약해 주세요.`
- **팩터 통계 평가**: `최근 20일 수익률과 상승일 거래량 증가 조합이 미국 주식 횡단면 예측력이 있는지 팩터로 검증해 주세요.`
- **로컬 데이터 가져오기**: `로컬의 data/futures_daily.xlsx 파일을 변환해 데이터 풀에 적재하고 거래일 누락 여부를 점검해 주세요.`
- **맞춤 HTML 리포트**: `비교 차트에 낙폭 구간 표시와 월별 수익률 히트맵을 추가하고, 브라우저에서 읽을 수 있는 독립 HTML 연구 리포트를 만들어 주세요.`

</details>

---

## 4가지 핵심 객체 및 포지셔닝

모호한 "Alpha" 계층을 제거하고 4가지 직교 객체로 연구와 거래 흐름을 정돈했습니다:

| 핵심 객체 | QRS에서의 역할 |
| --- | --- |
| **전략 · Strategy** | 매매 규칙, 포지션 사이징, 손절·익절 및 멀티 팩터 결합 로직 전체 |
| **팩터 · Factor** | `available_at`(이용 가능 시각)과 통계 검증을 갖춘 재사용 가능한 상태형·이벤트형 피처 |
| **실험 · Experiment** | 코드, 데이터 버전, 기간, 파라미터, 거래 비용을 고정하는 불변 연구 스냅샷 |
| **배포 · Deployment** | 모의·실거래 계좌의 지속 실행 관리(릴리스 및 주문 권한을 계좌별 독립 제어) |

<details>
<summary><strong>VN.py / Qlib / RD-Agent / TradingAgents와의 포지셔닝 비교</strong></summary>

| 프로젝트 | 핵심 초점 | QRS와의 관계 및 차이 |
| --- | --- | --- |
| **VN.py(VeighNa)** | 알고리즘 트레이딩 프레임워크 및 브로커 게이트웨이 | QRS가 백테스트 및 지속 배포의 기본 거래 엔진으로 재사용 |
| **Qlib** | 머신러닝 중심 퀀트 투자 연구 플랫폼 | ML 파이프라인 중심. QRS는 Coding Agent 협업, 불변 실험 계약, 배포 관찰에 집중 |
| **RD-Agent** | 자율형 팩터·모델 R&D Agent | 자체 자율 루프 내장. QRS는 모델·클라이언트 중립으로 본인의 Coding Agent와 직접 결합 |
| **TradingAgents / Vibe-Trading** | 멀티 Agent 의사결정 시뮬레이션 및 대화형 도구 | 자연어 기반 매매 흐름 중심. QRS는 시점 데이터 풀, 장부 대조 검증, 주문 게이트 기반 지속 모니터링 중심 |
| **QRS** | **Coding Agent를 위한 퀀트 연구 작업 공간** | 금융 도메인 전용 하네스(시점 데이터 풀, 불변 계약, 내장 Skills, TradingView 대시보드, 주문 게이트) |

</details>

<details>
<summary><strong>자주 묻는 질문(FAQ)</strong></summary>

- **QRS와 VN.py는 어떤 관계인가요?** VN.py는 QRS의 기본 백테스트·지속 거래 프레임워크입니다. QRS는 그 위에 미래 참조 방지 데이터 풀, 실험 고정, 팩터 통계, MT5 포함 멀티 엔진 검증, 읽기 전용 대시보드, 주문 제어 계층을 더합니다.
- **어떤 Coding Agent와 모델을 지원하나요?** 모델과 클라이언트에 완전히 중립적입니다. Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity 등이 `.agents/skills/`와 `qrs` CLI를 통해 바로 동작합니다.
- **미래 참조 편향은 어떻게 방지하나요?** 모든 데이터는 `DataFeed`와 `PITDataPanel`을 통해 읽히며 행별 `available_at`, 거래소 캘린더, 라벨 확정 시점을 엄격히 검증합니다.
- **내 전략 코드와 브로커 인증 정보는 안전한가요?** 전략과 비밀 정보가 없는 설정은 로컬 Git으로 관리할 수 있습니다. 인증 정보, 원본 데이터, 실행 저장소는 버전 관리에서 제외합니다. 배포 화면은 읽기 전용이며 브라우저에서 표시 설정을 바꿀 수 있습니다.

</details>

<details>
<summary><strong>개발자 및 CLI 빠른 참조</strong></summary>

Linux에서는 저장소 루트에서 `scripts/web/start-web-stack.sh prepare`를 실행한 다음 `scripts/web/start-web-stack.sh start`로 시작할 수 있습니다. 처음 준비할 때 새 작업 공간에 예제를 복사합니다. 각 구성 요소를 따로 설치하고 예제를 실행하려면 아래 절차를 따르세요.

Python 3.13, `uv`, Git, Node.js / `pnpm`(버전은 `frontend/package.json` 참조)이 필요합니다:

```bash
git clone https://github.com/Sven-LI-sankyuu/QRS.git
cd QRS

# 1. 백엔드 설치(VN.py 확장 포함; 데이터 및 오프라인 팩터 전용은 ./backend)
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. 오프라인 합성 예제 전체 실행
.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/local
export QRS_WORKSPACE="$PWD/workspaces/local"

# 3. 웹 인터페이스 빌드 및 실행(기본 http://127.0.0.1:16888)
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
.venv/bin/qrs api serve        # 터미널 1(동일한 QRS_WORKSPACE 설정)

# 터미널 2(동일한 QRS_WORKSPACE 설정)
export QRS_WORKSPACE="$PWD/workspaces/local"
cd frontend
pnpm start
```

빠른 확인에는 위의 10거래일 예제를 사용하세요. [오프라인 종합 예제](../../workspaces/examples/quickstart_showcase/README.md)는 1년간의 비교 백테스트, 두 팩터 분석, 14종목 순환 매매와 일시 정지 상태로 끝나는 모의 거래를 실행합니다. 수 분 이상 걸릴 수 있습니다. 새 빈 디렉터리를 지정하고 두 서버에 같은 작업 공간을 설정한 뒤 `workspaces/showcase/result.json`의 링크를 확인하세요.

```bash
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

Python 확장 기능으로 `vnpy`, `ibkr`, `data`, `research`, `ml`, `gpu`, `full`을 선택할 수 있습니다. 전체 명령은 `qrs --help`로 확인하세요. 기여할 때는 저장소를 복제한 뒤 `git config core.hooksPath .githooks`를 한 번 실행하면 푸시할 때 로컬에서 간단한 검사를 실행합니다. 공식 저장소에서는 풀 리퀘스트와 `main` 브랜치 푸시에 대해 전체 검증을 실행합니다. 개별 재검사에는 `python3 scripts/ci/pre_push.py --quick`을, 전체 로컬 CI 검증에는 `bash scripts/ci/check-ci.sh all`을 사용하세요.

</details>

---

## 링크 · 감사의 글 · 라이선스

- **문서**: [공식 사이트](https://qrs.sven-li.com/en/) · [빠른 시작(EN)](https://qrs.sven-li.com/docs/tldr/?lang=en-US) · [데이터 소스(EN)](https://qrs.sven-li.com/docs/data-sources/?lang=en-US) · [아키텍처(중국어)](https://qrs.sven-li.com/docs/system-architecture) · [시작 가이드(중국어)](../GettingStarted.md) · [Issues](https://github.com/Sven-LI-sankyuu/QRS/issues)

**[VN.py / VeighNa](https://github.com/vnpy/vnpy)**의 메인테이너와 생태계 프로젝트에 감사드립니다(상세 내역은 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)). QRS 자체 코드와 문서는 [AGPL-3.0-only](../../LICENSE) 라이선스를 따르며, 별도 라이선스 문의는 [COMMERCIAL.md](../../COMMERCIAL.md)를 참조하세요.

> **면책 고지**: 본 프로젝트는 학술 교류 목적으로만 제공됩니다. 어떠한 조직, 기관 또는 개인의 견해나 입장을 대변하지 않으며, 투자 또는 법률 자문을 구성하지 않습니다.

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-ko?name=Sven-LI-sankyuu-qrs-readme-ko&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS Korean README visits" height="36" />
  </a>
</p>
