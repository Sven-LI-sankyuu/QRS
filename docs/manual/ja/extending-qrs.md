# 拡張開発

各仕様を実装し検査を通すと、新しいルール、データ、エンジンや通知先にも照会と分析画面を使えます。

## 戦略と因子のプラグイン

パッケージか作業領域のソースを選びます。

### Python パッケージ

`workspaces/examples/` に実行できる二つの例があります。

- `workspaces/examples/custom_strategy_plugin/` は戦略、Pydantic パラメーターとメタデータを提供します。
- `workspaces/examples/custom_factor_plugin/` は `available_at` と意味を持つ因子を登録します。

導入後 `qrs.plugins` で検出します。実験とともにコードの要約値と依存関係の版を固定します。

### 作業領域とローカル拡張

研究コードは `workspaces/local/` に置き、`qrs workspace register <kind> <name>` と `qrs workspace retire <kind> <name> <version>` を使います。廃止で現行参照を外し、固定記録と実行事実を残します。専用通信、独自エンジン、機関向け接続部は `workspaces/local/extensions/<purpose>/` から明示選択して実験か運用版とともに固定します。

## 配信元を加える

公開仕様は `backend/src/qrs/data/sources/`、ローカル設定と専用配信元は作業領域に置きます。

1. `DataFeed` を `<provider>.<topic>.<frequency>[.<adjustment>]`（例 `alpaca.us_equity.1d.split`）とし、提供者、型、頻度、通貨、調整、範囲、時計を定義します。
2. 取得や変換で時刻、銘柄、必須数値列、実際の `available_at` を揃えます。直結とプロキシに共通の通信層を使います。
3. `data/assets/feed_merge.py` で定義、重複、日程と利用時刻を確認し、一括公開します。競合と元の分割を残します。
4. 必要なら `configs/data/feed-schedules.yaml` に日程と依存関係を宣言します。`qrs data feeds`、`qrs data doctor`、[データ](/data)で範囲と標本を確認します。

## バックテストエンジンを加える

まず VN.py の既存機能を確認します。MT5 や独自テスターは **Canonical Backtest Bundle v1.1** で照合と分析に参加できます。

### ファイル構成

| ファイル | 要件 | 内容 |
| --- | --- | --- |
| `raw/` | 必須 | 原報告、約定、口座記録、対応価格。認証情報とローカル絶対経路を除外 |
| `bundle_meta.json` | 必須 | `schema_version: "1.1"`、`engine_id`、`strategy_id`、設定、日付、`coverage_status`、単一時計（`utc` / `server_clock`）、開始資金、通貨精度、`cost_model`、`performance`、`evidence_tier`、`capabilities`、`native_metrics`、各ファイルの SHA-256 |
| `trades.parquet` | 必須 | 決済済み取引か約定。`gross_pnl`、費用、`net_pnl` を分け、不明費用は null とし `unknown_cost_reasons` に理由を記す |
| `daily_equity.parquet` | 日次純資産が完全な場合 | `initial_capital` を起点に固定日程順で `session_date`、`as_of`、`cash`、`equity`、`unrealized_pnl` |
| `daily_positions.parquet` / `weights.parquet` / `orders.parquet` / `cash_events.parquet` / `reference_prices.parquet` | 提供能力別 | `capabilities` で提供表を `true` とし `daily_positions` の含み損益合計を日次 `unrealized_pnl` と照合 |

### 二つの受入検査

- `qrs run verify-bundle` と `qrs-backtest-ingest` を使い、通貨最小単位の整数で四段階を照合します。会計等式、固有集計、ティック最大下落が引け最大下落以上などの境界を確認します。
- `compare_engine_bundles.py` で単一銘柄を摩擦あり・なしで比較し、約定価格、手数料、持越費用の差を分析します。

## 通知経路を加える

`backend/src/qrs/notifications/` で作業します。

1. `notifications/adapters/` の `feishu.py`、`webhook.py` に倣い `contracts.py` のイベントを描画して実際の受領結果を返します。
2. 作業領域の時刻と実際の発生時点を使い、概要と展開可能な技術情報を分けます。
3. `notifications/router.py` に登録し、遷移は `incidents.py`、重複防止は `store.py` を使います。`qrs notifications preview-routes`、`qrs notifications preview --event-file EVENT.json --output OUTPUT`、`qrs notifications status` / `list` で経路、表示と待ち行列を確認します。

## 結果を確認する

一時コードと出力は `temp/test_new_engine/` など `temp/` 内に置きます。実際の JSON、Parquet と表示を確認します。入力不足、未対応の設定、非互換の基準は明示的に失敗させます。

次は[開発規約](/docs/frontend-and-skills)です。
