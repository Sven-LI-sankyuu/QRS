<p align="center">
  🌐 <a href="README.md"><strong>🇨🇳 中文</strong></a> · <a href="README.en.md"><strong>🇺🇸 English</strong></a> · <a href="README.ja.md"><strong>🇯🇵 日本語</strong></a> · <strong>🇰🇷 한국어</strong>
</p>

> **얼리 프리뷰(Early Preview)**：QRS는 현재 활발하게 발전하고 있습니다. 사용 중인 Coding Agent로 로컬에서 직접 체험하고 Issue 등록이나 공동 개발에 참여해 보세요(웹 인터페이스는 중·영·일·한 4개 언어 즉시 전환을 지원하며, 전체 매뉴얼은 현재 중국어 버전을 제공합니다).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · Coding Agent를 위해 구축된 퀀트 연구 작업 공간" width="100%" />
</picture>

# QRS: Coding Agent를 위해 구축된 퀀트 연구 작업 공간

🌐 [공식 사이트](https://qrs.sven-li.com/) · 🎬 [데모 영상](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · 📖 [문서](https://qrs.sven-li.com/docs/tldr) · 🤖 [llms.txt](https://qrs.sven-li.com/llms.txt) · 🤝 [기여 가이드](CONTRIBUTING.md)

**QRS**(*Quant Research System*)는 **Coding Agent를 위해 설계된 오픈소스 로컬 퀀트 연구 및 트레이딩 작업 공간**입니다. Claude Code, Codex, DeepSeek Harness(`dsh`), WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity 등을 활용해 시장 가설을 재현 가능한 팩터 연구, VN.py 전략 백테스트, 지속적인 모의·실거래 배포로 연결합니다.

의미가 모호한 "Alpha" 계층을 제거하고 **전략(Strategy)**, **팩터(Factor)**, **실험(Experiment)**, **배포(Deployment)** 4가지 직교 객체로 연구 흐름을 정돈했습니다. 불변 계약, 디스크에 감사 가능하게 남는 산출물, CLI 기반 상태 제어와 읽기 전용 웹 대시보드의 엄격한 분리를 통해 연구자는 가설 수립과 복기에 집중할 수 있습니다.

## 한 문장으로 시작하기

로컬 파일 읽기·쓰기와 터미널 명령 실행이 가능한 Coding Agent(Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity 등)에 아래 문장을 그대로 보내세요:

```text
https://github.com/Sven-LI-sankyuu/QRS 를 로컬에 배포하고, 내장된 합성 예제를 처음부터 끝까지 실행한 뒤 웹 인터페이스를 띄워 브라우저에서 실험 결과를 볼 수 있게 확인해 주세요.
```

내장 오프라인 합성 예제는 API 키나 브로커 인증 정보 없이 바로 실행되며, 팩터 평가, VN.py 포트폴리오 백테스트, 로컬 모의 배포까지 전체 흐름을 검증합니다. 개인 전략 코드, 보유 데이터, 브로커 키는 모두 로컬의 독립 작업 공간에만 저장됩니다.

> **궁금한 점은 AI에게 저장소를 바로 읽혀 물어보세요**: 특정 기능이나 본인 아이디어를 QRS에서 시험할 수 있는지 알고 싶다면 `https://github.com/Sven-LI-sankyuu/QRS`와 `https://qrs.sven-li.com/llms.txt`를 ChatGPT, Claude, DeepSeek, WorkBuddy 등 웹 조회가 가능한 AI에 그대로 넣고 편하게 질문하세요.

## 데모 영상 및 웹 화면 미리보기

<a href="https://qrs.sven-li.com/media/qrs-launch-en.mp4">
  <img src="docs/assets/qrs-teaser-en-20s.gif" alt="QRS 20초 제품 핵심 미리보기: 팩터 검증, 캔들 매매 복기, 장중 낙폭 비교(공개 샘플)" width="100%" />
</a>

> 음성 포함 88초 공식 데모 영상 전체 보기: [English(MP4)](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · [中文版(MP4)](https://qrs.sven-li.com/media/qrs-launch-zh.mp4)

<img src="docs/assets/preview-backtest.png" alt="QRS 단일 종목 캔들 복기 대시보드: 주문 시점 고정 채널, 매매 마커, 매매 근거, 수익률·낙폭 이중 차트(공개 샘플)" width="100%" />

<img src="docs/assets/preview-portfolio.png" alt="QRS 다중 자산 4시간봉 포트폴리오 복기: 종목 추이 비교, 장중·종가 낙폭 대조 및 매매 시점 탐색(공개 샘플)" width="100%" />

<img src="docs/assets/preview-factor.png" alt="QRS 2단 컴팩트 팩터 연구 대시보드: 후보 랭킹, 분위별 누적 순자산, 롤링 Rank IC(공개 샘플)" width="100%" />

[매뉴얼 리더 미리보기](docs/assets/preview-docs.png)

## 4가지 핵심 개념 및 주요 기능

| 핵심 개념 | QRS에서의 역할 |
| --- | --- |
| **전략 · Strategy** | 매매 규칙, 포지션 사이징, 손절·익절 및 멀티 팩터 결합 로직 전체 |
| **팩터 · Factor** | `available_at`(이용 가능 시각)과 통계 검증을 갖춘 재사용 가능한 상태형·이벤트형 피처 |
| **실험 · Experiment** | 코드, 데이터 버전, 기간, 파라미터, 거래 비용을 고정해 나란히 비교하는 불변 연구 스냅샷 |
| **배포 · Deployment** | 로컬 모의 계좌, 브로커 모의 계좌, 실거래 계좌의 지속 실행 관리(릴리스·주문 권한을 계좌별 분리) |

현재 구현된 주요 기능:

- **체결에서 매매 근거까지 즉시 추적**: 전체 화면 워크벤치에서 3단 패널 비율을 자유롭게 조절하며 가격, 계좌 낙폭, 실제 보유 포지션을 함께 확인합니다. 캔들 차트에는 전략이 주문 시점에 실제 사용한 고정 채널·이동평균 값을 표시하며, 임시 참고 지표와 명확히 구분합니다.
- **VN.py 중심 규칙 공유 및 멀티 엔진 대조**: 기본 백테스트·지속 실행 프레임워크로 **VN.py(VeighNa)**를 재사용해 연구와 배포 간 규칙을 일치시킵니다. **MT5(MetaTrader 5)** 등 외부 엔진 결과도 표준 백테스트 번들 검증을 거쳐 동일한 화면으로 가져올 수 있습니다.
- **공개 팩터 카탈로그 및 선택적 가속 백엔드**: 기본 팩터 외에 공개 **Alpha158**(158개)과 **FactorMiner**(110개) 카탈로그를 제공합니다(**Alpha101**은 [arXiv:1601.00991](https://arxiv.org/abs/1601.00991)을 참고해 Agent가 작업 공간에서 직접 재현할 수 있으며, TradingView 공개 Pine 지표도 미래 참조 방지 검증이 포함된 Python 팩터로 변환해 평가·백테스트·배포까지 일관 재사용할 수 있습니다). Polars, 머신러닝(LightGBM / scikit-learn), PyTorch CUDA GPU 확장도 선택 설치 가능합니다.
- **미래 참조 방지 통합 데이터 풀**: 공개 일봉, 브로커 데이터, 사용자 보유 CSV / Parquet 정식 적재를 지원합니다(Excel은 Agent가 변환 후 적재). 시점 기반 대상 종목군(Point-in-Time Universe), 과거 수정 충돌 감지, Hot/Warm/Cold 계층 저장소 관리를 제공합니다.
- **읽기 전용 모니터링 및 독립 알림**: 모의·실거래 배포 웹 화면은 엄격히 읽기 전용을 유지하며, 생명주기·주문 권한·모니터링 상태를 분리 표시합니다. 입출금 영향을 제외한 수익률 보기와 실제 계좌 순자산 기반 리스크 관리를 함께 제공하며, Feishu 및 Webhook 알림도 선택 연동할 수 있습니다.

## 활용 프롬프트 예시

요청은 짧게 던져도 되고 세부 조건을 모두 지정해도 됩니다. 짧게 요청하면 Agent가 표준 표본 외 분할과 거래 비용을 채워 넣고, 구체적으로 지정하면 기간·필터·비용 모델을 정확히 고정합니다.

- **인기 지표·전략 검증**: `TradingView에서 인기 있는 SuperTrend와 Squeeze Momentum 지표를 미래 참조 방지 검증이 적용된 Python 팩터로 변환하고, 미국 주식 표본 외 구간에서 수수료와 슬리피지를 반영해 실제 성과와 주요 낙폭 구간을 보여 주세요.`
- **빠른 전략 테스트**: `SPY 일봉으로 이중 이동평균 교차 전략을 백테스트하고 전체 성과와 최대 낙폭 원인을 요약해 주세요.`
- **통제된 비교 실험**: `방금 만든 전략에 변동성 필터를 추가하고 기존 실험을 비교 대상으로 남기세요. 2018~2022년으로 파라미터를 설정하고 2023년 이후는 표본 외로 두고, 수수료와 슬리피지를 포함해 낙폭과 양방향 회전율을 비교해 주세요.`
- **팩터 통계 평가**: `최근 20일 수익률과 상승일 거래량 증가 조합이 미국 주식 횡단면 예측력이 있는지 팩터로 검증해 주세요.`
- **로컬 데이터 가져오기**: `로컬의 data/futures_daily.xlsx 파일을 변환해 데이터 풀에 적재하고 거래일 누락 여부를 점검해 주세요.`
- **모의 계좌 지속 관찰**: `검증한 추세 전략을 모의 계좌에 연결해 두고, 우선 주문 권한은 끈 상태로 동기화와 체결 기록을 확인하겠습니다.`
- **맞춤 차트 및 HTML 리포트**: `비교 차트에 낙폭 구간 표시와 월별 수익률 히트맵을 추가하고, 브라우저에서 읽을 수 있는 독립 HTML 연구 리포트를 만들어 주세요.`

## 독립 작업 공간 분리

전략, 팩터, 실험 계획 및 계좌 설정은 플랫폼 소스 코드와 분리된 독립 로컬 Git 작업 공간에서 버전 관리됩니다. 데이터 누락, 버전 충돌 및 실행 오류는 감추지 않고 그대로 드러냅니다.

## 주요 퀀트·AI 트레이딩 프로젝트와의 포지셔닝 비교

| 프로젝트 | 핵심 초점 | QRS와의 관계 및 차이 |
| --- | --- | --- |
| **VN.py(VeighNa)** | 알고리즘 트레이딩 프레임워크 및 브로커 게이트웨이 | QRS가 백테스트 및 지속 배포의 기본 거래 엔진으로 재사용 |
| **Qlib** | 머신러닝 중심 퀀트 투자 연구 플랫폼 | ML 파이프라인 중심. QRS는 Coding Agent 협업, 불변 실험 계약, 배포 관찰에 집중(공개 Alpha158 카탈로그 포함) |
| **RD-Agent** | 자율형 팩터·모델 R&D Agent | 자체 자율 루프 내장. QRS는 모델·클라이언트 중립으로 본인의 Coding Agent와 직접 결합 |
| **TradingAgents / Vibe-Trading** | 멀티 Agent 의사결정 시뮬레이션 및 대화형 도구 | 자연어 기반 매매 흐름 중심. QRS는 시점 데이터 풀, 장부 대조 검증, 주문 게이트 기반 지속 모니터링 중심 |
| **QRS** | **Coding Agent를 위한 퀀트 연구 작업 공간** | 금융 도메인 전용 하네스(데이터 풀, 불변 계약, 내장 Skills, 읽기 전용 대시보드, 주문 게이트) |

## 자주 묻는 질문(FAQ)

- **QRS와 VN.py는 어떤 관계인가요?** VN.py는 QRS가 기본으로 재사용하는 백테스트·지속 거래 프레임워크입니다. QRS는 그 위에 미래 참조 방지 데이터 풀, 실험 등록·고정, 팩터 통계, MT5를 포함한 멀티 엔진 표준 번들 검증, 읽기 전용 복기 UI, 안전한 배포 제어 계층을 더합니다.
- **어떤 Coding Agent와 모델을 지원하나요?** 모델과 클라이언트에 완전히 중립적입니다. 로컬 파일 편집과 셸 명령 실행이 가능한 Agent(Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity 등)라면 `.agents/skills/`와 `qrs` CLI를 통해 바로 동작합니다.
- **미래 참조 편향(Look-ahead Bias)은 어떻게 방지하나요?** 시세, 재무, 거시, 구성 종목 데이터는 모두 버전 관리되는 `DataFeed`와 `PITDataPanel`을 통해 읽히며 행별 `available_at`, 거래소 캘린더, 라벨 확정 시점을 엄격히 검증합니다.
- **내 전략 코드와 브로커 인증 정보는 안전한가요?** 모든 전략, 보유 데이터, 브로커 키는 로컬 독립 작업 공간에만 보관됩니다. 웹 대시보드는 읽기 전용이며 주문 제출 권한은 기본적으로 비활성화되어 있습니다.

<details>
<summary><strong>개발자 및 CLI 빠른 참조</strong></summary>

Python 3.13, `uv`, Git, Node.js / `pnpm`(버전은 `frontend/package.json` 참조)이 필요합니다:

```bash
# 1. 백엔드 설치(VN.py 확장 포함; 데이터 및 오프라인 팩터 전용은 ./backend)
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. 오프라인 합성 예제 전체 실행(팩터 연구 + VN.py 백테스트 + 로컬 모의 배포)
.venv/bin/python examples/classic_channel/run.py ./workspace
export QRS_WORKSPACE="$PWD/workspace"

# 3. 웹 인터페이스 빌드 및 실행(기본 http://127.0.0.1:16888)
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
.venv/bin/qrs api serve        # 터미널 1(동일한 QRS_WORKSPACE 설정)
pnpm --dir frontend start      # 터미널 2(동일한 QRS_WORKSPACE 설정)
```

선택적 Python 확장: `vnpy`, `ibkr`, `data`, `research`, `ml`, `gpu`, `full`. 전체 CLI 문서는 `qrs --help`를 확인하세요.

</details>

## 감사의 글 및 라이선스

QRS의 주 거래 경로 기반이 된 **[VN.py / VeighNa](https://github.com/vnpy/vnpy)**의 메인테이너, 기여자 및 생태계 프로젝트에 감사드립니다. 기타 의존성과 저작권 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 정리되어 있습니다.

QRS 자체 코드와 문서는 [AGPL-3.0-only](LICENSE) 라이선스를 따릅니다. 별도 라이선스 문의는 [COMMERCIAL.md](COMMERCIAL.md)를 참조하세요.

> **면책 고지**: 본 프로젝트는 학술 교류 목적으로만 제공됩니다. 어떠한 조직, 기관 또는 개인의 견해나 입장을 대변하지 않으며, 투자 또는 법률 자문을 구성하지 않습니다.

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-ko?name=Sven-LI-sankyuu-qrs-readme-ko&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS Korean README visits" height="36" />
  </a>
</p>
