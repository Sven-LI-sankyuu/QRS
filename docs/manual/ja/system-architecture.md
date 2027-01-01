# システム構成

開発に必要な層、領域、接続部、作業領域、コマンドと監視を説明します。

## 層とデータの流れ

Python の業務サービス、HTTP 照会、React 画面と監視プロセスが連携します。登録と取引制御はコマンドライン（CLI）を使います。稼働サービスが事実を記録します。実験索引は固定成果物から再構築できます。運用の `events.sqlite3` は一次記録です。台帳と監査証跡を保管します。ローカル画面では市況の構成保存と再現可能な結果の限定復元もできます。

```mermaid
flowchart TB
    CLI["qrs CLI<br/>登録、制御、JSON 出力"] --> SVC["業務サービス<br/>strategy · factor · experiment · deployment · data · brokers"]
    SVC --> DISK["永続記録<br/>DataFeed 分割、Experiment 成果物、Deployment events.sqlite3"]
    DISK --> REG["SQLite Registry<br/>再構築可能な索引"]
    DISK --> QS["QueryService<br/>結果と状態の閲覧"]
    REG --> QS
    QS --> CLI
    QS --> API["FastAPI 18999<br/>照会と限定復元"]
    API --> WEB["React + TanStack 16888<br/>ローカルと閲覧専用ログインで同一ビルド"]
    OPS["qrs ops supervise<br/>services.yaml + ops.db"] -.->|"区分別監視"| API
    OPS -.->|"区分別監視"| WEB
    OPS -.->|"区分別監視"| WORKERS["maintenance · deployment_runtime · gateway · notifications"]
```

## バックエンドの領域と基盤

Python 3.13 の依存関係は `uv` で管理します。ソースは `backend/src/qrs/` です。

| モジュール | 役割 |
| --- | --- |
| `contracts.py`、`config.py`、`io.py`、`plugins.py` | 共通 Pydantic 仕様、経路解決、ファイル操作、プラグイン検出 |
| `workspace.py`、`workspace_git.py` | `qrs init`、登録と廃止（`register` / `retire`）、ローカル Git |
| `data/` | `assets/` 版、`sources/` 提供元、`pipelines/` 結合と日程、`quality/` 監査、`research/` の `PITDataPanel` による時点参照 |
| `strategy/` | 定義、登録、合成、純正テンプレート、判断の変換 |
| `factor/` | 定義、古典式、`library/catalogs/` 出典、Polars・任意の PyTorch CUDA 計算、`evaluation/` 統計 |
| `experiment/` | `definition/` 登録と索引、`runs/` 状態、`backtest/engines/` VN.py・MT5 接続、`artifacts/` 照合と保存段階 |
| `deployment/`、`brokers/` | `deployment/` 継続運用、不変版、保存点と復旧。`brokers/` 口座仕様、`simulated`、`ibkr`、Alpaca、MT5 と照合 |
| `analytics/`、`api/`、`cli/` | 成績と要因分析、`QueryService` 経由の FastAPI 照会、Typer CLI |
| `notifications/` | SQLite 送信箱、イベント仕様、作業領域の経路、飛書・Webhook 接続、独立送信 |
| `storage/`、`ops/` | 内容で識別するソース保管、SQLite 索引、監視、再起動制限、警告 |

表示用の `audit_state × eligibility` と `lifecycle × execution_gate × health` はサーバーで一度組み立てます。一覧の行別照会や大量の詳細配列を避けます。

## 二つの互換層と作業領域

### 戦略、バックテスト、運用

VN.py のテンプレート、過去・リアルタイムエンジンを再利用します。資金解放、保有限度、保護、引けを含む入力、判断、状態、フィードバックを共有します。各実行の約定源と最終送信者は各一つです。MT5 純正テスターと端末にも登録、固定、四段階照合を適用します。

### 運用とブローカー

- **事実の変換**。残高記録、約定、明細、振替を手元の口座記録に統一します。確認済み振替を成績表示から除き、リスクと純資産には実資金を使います。
- **指示の変換**。標準要求をブローカー呼出しに変換し、運用と共同で停止、許可、重複防止を徹底します。

### プラットフォームと作業領域

戦略、因子、計画、口座設定、専用接続部は独立したローカル Git の `workspaces/local/` に、独自エンジンは `workspaces/local/extensions/<purpose>/` に置きます。正式コマンドと公開仕様を使い、中核や公開試験でユーザー実装を読み込みません。

## CLI と追加依存関係

### コマンド群

`qrs` の入口は `backend/src/qrs/cli/app.py` です。引数は `qrs <command> --help` で確認します。

| 種類 | 例 | 用途 |
| --- | --- | --- |
| `qrs init` | `--dir` / `--with-examples` / `--with-demo` | 設定、Git、任意の例を初期化 |
| `qrs workspace` | `register` / `retire` / `publish-view` | 作業項目の登録、廃止、審査後の公開 |
| `qrs source` / `qrs data` / `qrs universe` | `feeds` / `merge` / `import-feeds` / `audit` / `doctor` / `publish-factor-values` | 提供能力、四検査、取込、時点銘柄群と診断 |
| `qrs strategy` / `qrs factor` | `list` / `show` / `validate` / `show-run` | 定義、因果性検査、因子結果の確認 |
| `qrs experiment` / `qrs run` | `register` / `register-batch` / `run` / `verify-bundle` / `ingest-bundle` | 固定、`full`・`compact` 保存での実行、外部資料照合 |
| `qrs execution` | `inspect` / `freeze` / `check` / `status` / `audit` / `replay` | 独立した模擬口座、固定版、元注文、戦略への通知を照合 |
| `qrs deployment` / `qrs broker` | `create` / `prepare-release` / `set-state` / `halt` / `resume` / `view` | 模擬・本番運用、版、口座記録と停止の管理 |
| `qrs storage` / `qrs registry` | `report` / `prune --tier warm\|cold` / `rehydrate` | 容量報告、再現可能な詳細の整理、復元検証、索引再構築 |
| `qrs notifications` | `produce` / `status` / `list` / `preview` / `serve` | イベント作成、待ち行列と受領の確認、カード確認と送信 |
| `qrs market-watch` / `qrs api` / `qrs ops` | `serve` / `supervise` / `status` / `up` / `down` / `restart` | 三市場の更新、照会提供とサービス監視 |

### パッケージ

`qrs-sven` を導入します。コマンドとインポートは `qrs` です。基本はデータ、オフライン因子、ローカル模擬です。`vnpy` は過去と継続取引、`ibkr` は VN.py と IBKR、`data` は OpenBB、`research` は分析と Polars、`ml` は LightGBM と scikit-learn、`gpu` は PyTorch CUDA です。`full` は data、research、ibkr、ml を含みます。GPU は別途導入します。機能不足はエラーになります。

IBKR に接続する場合、`ibkr` と `full` のどちらでも[公式手順](https://www.interactivebrokers.com/docs/tws-api/doc/unique-configurations/updating-the-python-interpreter)に従い、同じ環境に `source/pythonclient` から `ibapi` を別途インストールします。版を固定する前にインポートとバージョンを確認します。

## 監視と通知

`qrs ops supervise --config <services.yaml>` を使います。YAML に引数配列、検査（`http`、`heartbeat`、`process`）、ログ循環を宣言し、状態は `ops.db` に置きます。

- `infra` は API、ウェブ、保守、送信です。終了後は間隔を広げ、連続障害時に再起動を遮断します。
- `trading_stateful` の既定動作では、異常終了時に監視プロセスが停止コマンドを実行し、`crashed_locked` にします。保有と台帳を照合してから明示的に復旧します。

独立した模擬口座では、`trading_stateful` に `reconcile_account` と `account` の死活監視を明示できます。監視プロセスは従来の口座、固定版、台帳で `start … resume` だけを実行します。送信は口座プロセスに限定されます。元の注文参照番号で未確定注文を照合し、戦略プロセスに結果を渡します。取引停止、一時停止、全送信禁止、使用済みの枠は再起動後も有効です。画面と通知は確定済みの記録を読みます。

完全な分足に必要な継続配信の枠を確保し、売り・買い気配は保護不足の銘柄に優先して割り当てます。戦略は判断時に利用できた情報を使います。口座は約定ごとに保護を確認し、翌日に届いた手数料も約定番号で照合します。

必要に応じ `configs/notifications/settings.yaml` を有効にします。`produce` が業務イベントを SQLite 送信箱に書き、別の `serve` が配信します。新規運用には既定値を使い、`metadata.notifications` で個別指定できます。

次は[拡張開発](/docs/extending-qrs)です。
