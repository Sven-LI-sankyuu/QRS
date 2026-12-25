# データ源と接続手順

データ画面で銘柄、期間、頻度、価格調整、利用可能時刻を照合し、範囲を満たす版を再利用します。接続準備の確認とは別に、公開版、最終収録日、監査結果で研究利用の可否を判断します。

公式資料の確認日は 2026-12-14 です。登録条件、無料枠、履歴の長さ、料金は地域、口座、商品ごとに提供元で確認してください。

## 利用条件別の四区分

| 条件 | データと用途 | 確認事項 |
| --- | --- | --- |
| 鍵不要 | 合成株価、指数、遅延開示、CSV / Parquet | オフラインで検査。Excel は変換し、列と利用可能時刻を照合 |
| 鍵不要 | [Yahoo Finance](https://finance.yahoo.com/) の米国調整日足・世界指数、[東方財富](https://quote.eastmoney.com/) の中国 A 株日足 | [Stooq](https://stooq.com/) は明示選択した米国株・ETF の表示用予備。[OpenBB](https://docs.openbb.co/) の調整前後の日足には data 拡張と取引日照合が必要 |
| 鍵不要 | [上海](https://www.sse.com.cn/assortment/stock/list/share/)・[深圳](https://www.szse.cn/market/product/stock/list/index.html) の現行一覧、[通達信](https://www.tdx.com.cn/products/data/data/g4day/) 日別一括資料、[上海の信用取引明細](https://www.sse.com.cn/market/othersdata/margin/detail/) | 手動の探索用。一覧から過去の構成は分からず、一括資料には株式以外も含み単位は未確認。信用取引は公開時刻不明で数量単位も証券別。集計には別資料が必要 |
| 鍵不要 | [CSI](https://www.csindex.com.cn/) 300・500 価格指数、[騰訊](https://stockapp.finance.qq.com/) 引け後の騰落銘柄数 | 必要時に手動取得。CSI の公表時刻と評価基準は未確認。騰落数は全ページと必須項目、範囲の検証後に公開。対象日の根拠がないため保存済み履歴のみ参照可能 |
| 鍵不要 | [Binance](https://github.com/binance/binance-public-data) 現物、USDT 無期限の約定とマーク価格、1時間・4時間・日足、資金調達料の実際の決済 | 期間ごとに確認。[Deribit](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency) の BTC インバースオプションは現時点の確認専用 |
| 連絡先 | 米国証券取引委員会（SEC）の開示、財務、業種 | アプリ名、メール、個別必須項目を確認 |
| 無料・段階制 | FRED 経済系列、Alpaca 相場と資産一覧、Massive 相場と銘柄情報 | 鍵を申請し履歴、遅延と市場範囲を選択 |
| 端末・ブローカー | IBKR 履歴・照合、MT5 パッケージ・接続 | ファイル、模擬端末、口座サービスの必要性を区別 |

## エージェントと利用者の分担

バージョンは `qrs data status --json`、仕様は `qrs data feeds --contract FEED_ID`、対応機能は `qrs source list` で確認します。指数と引け後の騰落数の例です。

```bash
qrs data collect-csi --symbol 000300.SSE --symbol 000905.SSE --start 2026-12-01 --end-exclusive 2026-12-23
qrs data collect-breadth YYYY-MM-DD
```

`qrs data collect-listing sse YYYY-MM-DD` または `szse` は当日分のみ新規取得できます。深圳には data 拡張が必要です。`qrs data collect-tdx YYYY-MM-DD` と `qrs data collect-margin YYYY-MM-DD` は内部日付を照合し、同日修正は `--refresh-reason` で記録します。元版と失敗記録を残し、既存範囲は再利用します。閲覧で収集は始まりません。現地の通信規則に従います。

`qrs data source-status FEED_ID` で停止、廃止、権限を確認します。共有ストレージの旧版で `LEGACY_SCOPE_REQUIRED` が出たら、[対象版の利用権](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md#旧数据的使用范围迁移) を確認して `qrs data grant-legacy FEED@REVISION --evidence '利用根拠'` を実行します。派生計算も許可される場合のみ `--derive` を付けます。元版は読み取り専用で、他のワークスペースには権限が移りません。

エージェントには不足項目の確認、ファイル整備、指定範囲の補完、修正照合、過去時点の銘柄集合の作成を依頼できます。鍵不要でも規約と地域・頻度制限を守ります。登録、権限、料金、端末ログインは本人が担当します。Git の除外を確認し、既存値を保って必要項目だけを `.env` に入力します。秘密を会話、画面、ログに貼らないでください。画面からコピーできるのは空の項目です。収集プロセスと画面の環境は別々に確認します。

## 登録先と設定

| 公式情報 | 設定 |
| --- | --- |
| [SEC EDGAR](https://www.sec.gov/about/developer-resources) | `.env` の `SEC_USER_AGENT` にアプリ名とメール。財務・業種には要求ごとの `contact_email` も必要。診断は共通欄のみ |
| [FRED](https://fred.stlouisfed.org/docs/api/api_key.html) | 無料登録後 `.env` の `FRED_API_KEY` を設定。金利や物価は公表・修正履歴を使い、現在値は確認専用 |
| [Alpaca 模擬](https://docs.alpaca.markets/us/docs/paper-trading) · [管理画面](https://app.alpaca.markets/) | 模擬専用はメール登録可。履歴は `.env` の `ALPACA_API_KEY` と `ALPACA_API_SECRET`。[契約](https://docs.alpaca.markets/docs/about-market-data-api) で IEX 単一市場の分足と SIP 統合日足・分足を区別 |
| Alpaca | 米国一覧は `ALPACA_API_ENDPOINT` に `https://paper-api.alpaca.markets/v2` または `https://api.alpaca.markets/v2`。配信はプロセスの鍵を使用。発注には別途運用と許可が必要 |
| [Massive](https://massive.com/dashboard/api-keys) · [料金](https://massive.com/pricing) | `.env` に `MASSIVE_API_KEY`。米国分足・時間足と過去の銘柄情報は契約期間、上場廃止、速度制限を確認。分割再開可 |
| [MT5 模擬](https://www.metatrader5.com/en/terminal/help/startworking/acc_open) | 条件と銘柄はブローカーが決定。既存パッケージの照合はログイン不要。新規テストは端末から出力。橋渡し用プロセスだけが `QRS_MT5_BRIDGE_TOKEN`（24文字以上）を読みます。取引パスワードは保存禁止 |
| [IBKR 設定](https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/) | 米国通常時間の1分足は ibkr 拡張を入れローカル模擬接続。実際のポートを確認。模擬／本番の既定値は IB Gateway 4002／4001、TWS 7497／7496 |
| [IBKR 契約](https://www.interactivebrokers.com/support/faq/content/market-data-subscriptions-needed-trading-27277437) · [Flex](https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction) | 収集プロセスに `QRS_IBKR_PAPER_HOST`、`QRS_IBKR_PAPER_PORT`、`QRS_IBKR_PAPER_CLIENT_ID`、`QRS_IBKR_PAPER_ACCOUNT` を設定。`.env` だけでは不足。商品別追加契約、接続設定、非公開 Flex、本番権限を個別管理 |

```text
qrs data doctor --json で不足設定、依存関係、収録範囲を確認してください。値の表示、ブローカー接続、通知送信はせず、通信障害の調査時だけ qrs data doctor --online --json を使ってください。
```

## 制限ネットワークとプロキシ

1. `qrs data doctor --json` で `access.checks` を確認します。プロセス環境を優先します。認証、契約、端末、版は別途検証します。
2. `git ls-files -- .env configs/network/proxy.yaml` が空で `git check-ignore .env configs/network/proxy.yaml` に両方が出ることを確認します。必要なら `.git/info/exclude` に `/.env` と `/configs/network/proxy.yaml` を追加します。追跡済みなら入力を止め、追跡と漏えいを調査します。`proxy.yaml.example` を残し、実ファイルがない場合のみ複製します。
3. `configs/network/proxy.yaml` で設定を有効にし、`configs/data/transport-policy.yaml` の `providers` で `proxy_profile` を選びます。上位の `QRS_TRANSPORT_<PROVIDER>` を確認し、許可された接続だけ変更します。システム設定は維持します。
4. 通信診断用 `qrs data doctor --online --json` はプロキシを別途調べ、有効で通信方針のある提供元の最初の許可ドメイン直下に HEAD を送ります。鍵があっても対象が空の場合があります。応答と時間はその要求のみを示し、画面には履歴が残らず未検査と表示されます。

障害時は提供元、宛先、実際の経路と失敗段階を確認します。名前解決の失敗にはリゾルバーの証拠が必要で、プロキシ側でも起こります。タイムアウトだけでは原因を断定できません。設定、到達性、`qrs data list` の公開範囲を個別に確認し、未取得分は未検証とします。

## 相場と独立した通知

[Feishu](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot) で寄り前、取引中、引け後に通知できます。`configs/notifications/settings.yaml` は既定で無効です。有効化時は `channels.yaml` と `routes.yaml` を確認します。既定では `.env` の `FEISHU_BOT_WEBHOOK` が必須で署名用 `FEISHU_BOT_SECRET` は任意です。独自設定の変数名を確認します。診断で送信は行いません。

## 今後の個別ガイド

MT5 模擬口座とティック出力、Alpaca 模擬と配信、IBKR 契約と Flex 照合、Massive 月別再開と過去の銘柄情報を順次扱います。次は [戦略研究](/docs/strategy-research) です。
