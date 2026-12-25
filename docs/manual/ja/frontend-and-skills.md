# 開発規約

開発の境界、ウェブのビルド、共通部品、エージェントのスキル、参考資料を説明します。

## 研究と基盤開発

- **研究**。戦略、因子、比較、口座設定は `workspaces/local/` に置きます。研究時は `backend/src/qrs/`、`frontend/`、`scripts/` を変更しません。
- **基盤**。モデル、照会、API、部品は個別戦略、口座、経路から独立させます。`workspaces/examples/classic_channel/run.py` などの公開合成例で全工程を検証します。

`ruff format` と `ruff check` を実行します。Python のモジュール、クラス、関数には短い中国語の説明文を付けます。TypeScript と TSX は空白2字、複数行、小さな部品を使い、可能なら OpenAPI から型を生成します。

## フロントエンド規約

初回はブラウザーに合う言語か英語を使います。設定 → 外観 → 言語で 简体中文、简体中文（中文优先）、English、日本語、한국어 を選べます。英語以外は (Language) を併記します。中国語優先は英語の反復を省きます。日韓の未訳表示は英語になります。同じ配信元のタブ間で同期します。マニュアルは四言語で章ごとに切替え、中国語二種は本文を共有します。研究名と履歴は原文を保ちます。

概要とデータから同じ警告欄を開きます。通常は修復指示をコピーします。開発者向けを選ぶと既存の課題を確認し、必要に応じ匿名化して報告する指示になります。ブラウザーはコピーだけを行うのでエージェントに貼り付けます。案内は Esc で終了し矢印で移動します。

### 二つのビルド

`frontend/` は `pnpm`、Vite、React 19、TypeScript、Tailwind CSS v4、TanStack Router、TanStack Query を使います。両方とも `docs/manual/` を読みます。

- `pnpm build` はローカルと公開閲覧用です。`GET /api/runtime-config` で利用形態と機能を取得します。
- `pnpm build:pages` は `/api` 要求のない静的 GitHub Pages を作ります。ブランド画面と三列の閲覧画面を共有し、`basepath` に対応し各ページの HTML を作ります。

### 部品と配置

`vendor/next-shadcn-dashboard-starter` と `@base-ui/react` に基づく `frontend/src/components/ui/` を使います。

| 用途 | 部品 |
| --- | --- |
| 入力、対話、引出し、バッジ、横欄、ヒント | `@/components/ui/*`、選択は `ui/select` |
| 一覧 | `@/components/data-table` で検索、絞込、整列、改ページ |
| 同列画面 | `ViewTabs`、`TabsList variant="line"`、透明背景と2pxの下線 |
| 金融・統計図 | 純資産、下落、価格は TradingView Lightweight Charts、分布は Apache ECharts を必要時に読込 |
| 公式サイトと文書 | `/about` は単色幾何、`/docs/*` は `react-markdown`、`remark-gfm`、遅延読込の Mermaid |

1. 概要（`/`）を戦略研究、因子研究、運用、基盤の上に、文書と設定を下に置きます。`/settings` で外観を選びます。明暗を固定しなければシステムに従います。
2. `DataTable` の絞込はツールバーに置きます。戦略と因子は識別列、根拠や式、実験、設定定義を共有し、戦略には運用も表示します。
3. 分析には小さな識別欄、一行の主要指標、同期した12列、折り畳んだ詳細を使います。
4. 表題、単位、列、操作で意味を伝えます。欠落、遅延、基準差、障害を明示し、数値は `font-mono tabular-nums` で右寄せします。

## エージェントのスキル

`.agents/skills/` の `qrs-*` は基盤の必須手順です。研究に合わせて `research-*` を選びます。

| 分類 | スキル | 作業 | 検査 |
| --- | --- | --- | --- |
| 基盤 | `qrs-development` | 中核、API、ウェブ | 四領域、研究境界、データ、プロセス、部品 |
| 基盤 | `qrs-market-watch` | 配置、監視一覧、独自表示 | 版、範囲、図、研究移行 |
| 基盤 | `qrs-workflow` | 検証、比較、因子 | 登録、読取専用 `DataFeed`、固定、ウェブ一覧 |
| 基盤 | `qrs-data` | 取込、構成履歴、診断 | 資産層、通信、依存、`PITDataPanel`、`qrs data doctor` |
| 基盤 | `qrs-backtest-ingest` | MT5 など外部検証 | Canonical v1.1、四段階照合、一覧確認 |
| 基盤 | `qrs-deployment` | 模擬、本番、`qrs ops` | `Release`、送信権限、監視、明細、警告 |
| 研究 | `research-factor` | 設計、標本外劣化 | 因果性、品質、銘柄間・イベント検査、重複 |
| 研究 | `research-futures-attribution` | 単一先物、つなぎ足、CFD | 半年、1年、3年、週・月収益、局面、下落 |

## 参考資料

項目定義と仕様は公開リポジトリで確認します。

- [原則](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Principle.md)は用語と貢献の境界を説明します。
- [構成](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Architecture.md)はモジュール、設定、データの流れを説明します。
- [入門](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/GettingStarted.md)は依存関係、合成試験、ローカル起動を扱います。
- [データ配信](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md) · [検証資料](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BacktestEngineCanonical.md) · [戦略の一致](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/StrategyCoreParity.md) · [因子研究](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/FactorResearch.md) · [ブローカー運用](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BrokerDeployment.md) · [通知](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/Notifications.md)。
