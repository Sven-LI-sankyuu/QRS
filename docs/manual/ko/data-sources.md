# 데이터 출처 및 연결 안내

데이터 화면에서 종목, 기간, 주기, 가격 조정과 이용 가능 시각을 확인하고 범위를 충족하는 버전을 재사용합니다. 연결 준비와 별도로 게시 버전, 최종 수록일과 감사 결과로 연구 가능 여부를 판단합니다.

공식 자료 확인일은 2026-12-14입니다. 등록 조건, 무료 한도, 과거 범위와 요금은 지역, 계좌, 상품에 따라 제공처에서 확인하세요.

## 이용 조건별 네 가지 분류

| 조건 | 자료와 용도 | 확인 사항 |
| --- | --- | --- |
| 키 불필요 | 합성 주가, 지수, 지연 공시, CSV / Parquet | 오프라인 검사. Excel 변환 후 열과 이용 가능 시각 확인 |
| 키 불필요 | [Yahoo Finance](https://finance.yahoo.com/) 미국 수정 일봉과 세계 지수, [둥팡차이푸](https://quote.eastmoney.com/) 중국 A주 일봉 | [Stooq](https://stooq.com/)는 명시적으로 선택한 미국 주식과 ETF 표시용 예비 자료. [OpenBB](https://docs.openbb.co/) 조정 전후 일봉은 data 확장과 거래일 검증 필요 |
| 키 불필요 | [상하이](https://www.sse.com.cn/assortment/stock/list/share/)와 [선전](https://www.szse.cn/market/product/stock/list/index.html) 현행 목록, [퉁다신](https://www.tdx.com.cn/products/data/data/g4day/) 일별 묶음, [상하이 신용 거래 내역](https://www.sse.com.cn/market/othersdata/margin/detail/) | 수동 탐색용. 목록은 과거 편입 근거가 없고 묶음은 주식 외 상품을 포함하며 단위 미확인. 신용 거래 공개 시각은 불명확하고 수량 단위도 증권별로 달라 집계 자료가 별도로 필요 |
| 키 불필요 | [CSI](https://www.csindex.com.cn/) 300·500 가격 지수, [텐센트](https://stockapp.finance.qq.com/) 마감 후 상승·하락 종목 수 | 필요할 때 수동 수집. CSI 발표 시각과 평가 기준 미확인. 상승·하락 수는 전체 페이지, 필수 항목과 범위 검증 후 게시. 기준일 근거가 없어 저장된 과거 자료만 조회 가능 |
| 키 불필요 | [Binance](https://github.com/binance/binance-public-data) 현물, USDT 무기한 체결과 표시 가격, 1시간·4시간·일봉, 실제 펀딩비 정산 | 기간별 확인. [Deribit](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency) BTC 역방향 옵션은 현재 시점 확인 전용 |
| 연락처 | 미국 증권거래위원회(SEC) 공시, 재무, 업종 | 앱 이름, 이메일과 개별 필수 항목 확인 |
| 무료·등급제 | FRED 경제 지표, Alpaca 시세와 자산 목록, Massive 시세와 종목 정보 | 키 신청 후 이력, 지연과 시장 범위 선택 |
| 단말기·브로커 | IBKR 내역과 검증, MT5 패키지와 연결 | 파일, 모의 단말기, 계좌 서비스 필요 여부 구분 |

## 에이전트와 사용자 역할

버전은 `qrs data status --json`, 규격은 `qrs data feeds --contract FEED_ID`, 지원 기능은 `qrs source list` 로 확인합니다. 지수와 마감 후 등락 수 수집 예시입니다.

```bash
qrs data collect-csi --symbol 000300.SSE --symbol 000905.SSE --start 2026-12-01 --end-exclusive 2026-12-23
qrs data collect-breadth YYYY-MM-DD
```

`qrs data collect-listing sse YYYY-MM-DD` 또는 `szse` 는 당일만 새로 가져올 수 있습니다. 선전은 data 확장이 필요합니다. `qrs data collect-tdx YYYY-MM-DD` 와 `qrs data collect-margin YYYY-MM-DD` 는 내부 날짜를 확인하고 당일 수정은 `--refresh-reason` 으로 기록합니다. 원본과 실패 기록을 보관하고 기존 범위를 재사용합니다. 조회만으로 수집이 시작되지 않습니다. 로컬 통신 규칙을 지킵니다.

`qrs data source-status FEED_ID` 로 중지, 종료, 권한을 확인합니다. 공유 저장소의 이전 버전에서 `LEGACY_SCOPE_REQUIRED` 가 나오면 [해당 버전 이용 권한](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md#旧数据的使用范围迁移)을 확인한 후 `qrs data grant-legacy FEED@REVISION --evidence '사용 근거'` 를 실행합니다. 파생 계산까지 허가된 경우만 `--derive` 를 추가합니다. 원본은 읽기 전용이며 다른 작업 공간에는 권한이 부여되지 않습니다.

에이전트에는 누락 확인, 파일 준비, 지정 범위 보충, 수정 검증과 과거 시점의 종목군 구성을 맡깁니다. 키 없이도 약관, 지역 및 속도 제한을 지킵니다. 가입, 승인, 요금 선택과 단말기 로그인은 직접 합니다. Git 제외 여부를 확인하고 기존 값을 유지하면서 필요한 항목만 `.env` 에 입력합니다. 비밀 정보는 대화, 화면, 로그에 넣지 마세요. 화면에서는 빈 키만 복사합니다. 수집 프로세스와 화면 환경은 각각 확인합니다.

## 등록 및 설정

| 공식 정보 | 설정 |
| --- | --- |
| [SEC EDGAR](https://www.sec.gov/about/developer-resources) | `.env` 의 `SEC_USER_AGENT` 에 앱과 이메일 입력. 재무·업종은 요청별 `contact_email` 도 필요. 진단은 공통 항목만 확인 |
| [FRED](https://fred.stlouisfed.org/docs/api/api_key.html) | 무료 등록 후 `.env` 에 `FRED_API_KEY` 설정. 금리와 물가는 발표·수정 이력 사용. 현재 값은 확인 전용 |
| [Alpaca 모의](https://docs.alpaca.markets/us/docs/paper-trading) · [관리 화면](https://app.alpaca.markets/) | 모의 전용은 이메일 가입 가능. 이력은 `.env` 의 `ALPACA_API_KEY` 와 `ALPACA_API_SECRET` 사용. [요금제](https://docs.alpaca.markets/docs/about-market-data-api)에서 IEX 단일 거래소 분봉과 SIP 통합 일봉·분봉 구분 |
| Alpaca | 미국 목록은 `ALPACA_API_ENDPOINT` 에 `https://paper-api.alpaca.markets/v2` 또는 `https://api.alpaca.markets/v2` 설정. 실시간은 프로세스의 키 사용. 주문은 별도 배포 및 승인 필요 |
| [Massive](https://massive.com/dashboard/api-keys) · [요금](https://massive.com/pricing) | `.env` 에 `MASSIVE_API_KEY` 설정. 미국 분봉·시간봉과 과거 종목 정보의 기간, 상장 폐지, 속도 제한 확인. 구간별 재개 가능 |
| [MT5 모의](https://www.metatrader5.com/en/terminal/help/startworking/acc_open) | 브로커가 조건과 종목 결정. 기존 패키지 검증은 로그인 불필요. 새 테스트는 단말기에서 내보내기. 브리지 프로세스만 `QRS_MT5_BRIDGE_TOKEN` (24자 이상) 사용. 거래 암호 저장 금지 |
| [IBKR 설정](https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/) | 미국 정규장 1분봉은 ibkr 확장 설치 후 로컬 모의 접속. 실제 포트 확인. 모의/실거래 기본값은 IB Gateway 4002/4001, TWS 7497/7496 |
| [IBKR 구독](https://www.interactivebrokers.com/support/faq/content/market-data-subscriptions-needed-trading-27277437) · [Flex](https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction) | 수집 프로세스에 `QRS_IBKR_PAPER_HOST`, `QRS_IBKR_PAPER_PORT`, `QRS_IBKR_PAPER_CLIENT_ID`, `QRS_IBKR_PAPER_ACCOUNT` 설정. `.env` 만으로는 부족. 상품별 추가 구독, 연결 설정, 비공개 Flex와 실거래 권한을 개별 관리 |

```text
qrs data doctor --json 으로 누락 설정, 의존성과 범위를 확인해 줘. 값 표시, 브로커 연결, 알림 발송은 하지 말고 통신 문제를 진단할 때만 qrs data doctor --online --json 을 사용해 줘.
```

## 제한된 네트워크와 프록시

1. `qrs data doctor --json` 으로 `access.checks` 를 확인합니다. 프로세스 환경이 우선입니다. 인증, 구독, 단말기, 버전은 별도 검증합니다.
2. `git ls-files -- .env configs/network/proxy.yaml` 출력이 없고 `git check-ignore .env configs/network/proxy.yaml` 에 두 항목이 있는지 확인합니다. 필요하면 `.git/info/exclude` 에 `/.env` 와 `/configs/network/proxy.yaml` 을 추가합니다. 추적 중이면 입력을 중단하고 추적 및 유출 여부를 조사합니다. `proxy.yaml.example` 을 유지하고 실제 파일이 없을 때만 복사합니다.
3. `configs/network/proxy.yaml` 에서 설정을 켜고 `configs/data/transport-policy.yaml` 의 `providers` 에 `proxy_profile` 을 지정합니다. 우선하는 `QRS_TRANSPORT_<PROVIDER>` 를 확인하고 허용된 연결만 변경합니다. 시스템 설정은 유지합니다.
4. 통신 진단용 `qrs data doctor --online --json` 은 프록시를 별도로 확인하고 통신 정책이 있는 활성 제공처의 첫 허용 도메인 루트에 HEAD를 보냅니다. 키가 있어도 대상이 없을 수 있습니다. 응답과 시간은 해당 요청만 나타내며 화면은 이력을 저장하지 않아 미검사로 표시됩니다.

오류 시 제공처, 대상, 실제 경로와 실패 단계를 확인합니다. 이름 해석 실패는 해석기의 근거가 필요하며 프록시에서도 발생합니다. 시간 초과만으로 원인을 단정할 수 없습니다. 설정, 연결, `qrs data list` 의 게시 범위를 각각 확인하고 미수집 부분은 미검증으로 둡니다.

## 시세와 별도인 알림

[Feishu](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)로 장전, 장중, 마감 후 알림을 받을 수 있습니다. `configs/notifications/settings.yaml` 은 기본적으로 꺼져 있습니다. 활성화할 때 `channels.yaml` 과 `routes.yaml` 을 확인합니다. 기본 설정은 `.env` 의 `FEISHU_BOT_WEBHOOK` 이 필수이며 서명용 `FEISHU_BOT_SECRET` 은 선택입니다. 사용자 지정 변수명을 확인합니다. 진단은 메시지를 발송하지 않습니다.

## 후속 안내

MT5 모의 계좌와 틱 내보내기, Alpaca 모의 및 시세, IBKR 구독과 Flex 검증, Massive 월별 재개와 과거 종목 정보를 다룰 예정입니다. 다음은 [전략 연구](/docs/strategy-research)입니다.
