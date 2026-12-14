<p align="center">
  🌐 <a href="README.md"><strong>🇨🇳 中文</strong></a> · <a href="README.en.md"><strong>🇺🇸 English</strong></a> · <strong>🇯🇵 日本語</strong> · <a href="README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

> **アーリープレビュー（Early Preview）**：QRS は現在も活発に開発を進めています。お使いの Coding Agent でローカル体験し、Issue の起票や共創にぜひご参加ください（Web 画面は中・英・日・韓の 4 言語即時切替に対応しており、詳細マニュアルは現在中国語版を提供しています）。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · Coding Agent のために構築されたクオンツ研究ワークスペース" width="100%" />
</picture>

# QRS：Coding Agent のために構築されたクオンツ研究ワークスペース

🌐 [公式サイト](https://qrs.sven-li.com/) · 🎬 [デモ動画](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · 📖 [ドキュメント](https://qrs.sven-li.com/docs/tldr) · 🤖 [llms.txt](https://qrs.sven-li.com/llms.txt) · 🤝 [貢献ガイド](CONTRIBUTING.md)

**QRS**（*Quant Research System*）は、**Coding Agent のために設計された、オープンソースかつローカル実行型のクオンツ研究・売買ワークスペース**です。Claude Code、Codex、DeepSeek Harness（`dsh`）、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity などを用い、市場仮説を再現可能な因子研究、VN.py バックテスト、継続的な模擬・本番運用へと一貫してつなげます。

曖昧になりやすい「Alpha」層を排し、システム全体を **戦略（Strategy）**・**因子（Factor）**・**実験（Experiment）**・**運用（Deployment）** の 4 つの直交オブジェクトに整理しました。不変契約、監査可能なディスク成果物、コマンドラインによる厳格な変更管理と読み取り専用 Web 画面の分離によって、研究者は仮説設計と振り返り判断に集中できます。

## ひとことから始める

ローカルファイルの読み書きとターミナル実行が可能な Coding Agent（Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity など）に、そのまま次の一文を送ってください：

```text
https://github.com/Sven-LI-sankyuu/QRS をローカル環境にセットアップして、同梱のサンプルを一通り実行し、Web 画面を起動してブラウザで実験結果を確認できる状態にしてください。
```

同梱のオフライン合成サンプルは API キーやブローカー認証情報なしでそのまま動作し、因子評価、VN.py ポートフォリオ・バックテスト、ローカル模擬運用まで一連の流れを検証できます。ご自身の戦略コード、独自データ、ブローカー認証情報はすべてローカルの独立ワークスペース内に留まり、外部へ送信されません。

> **分からない点はそのまま AI にリポジトリを読ませる**：仕様の確認やご自身のアイデアが QRS で検証できるか知りたい場合は、`https://github.com/Sven-LI-sankyuu/QRS` と `https://qrs.sven-li.com/llms.txt` を ChatGPT、Claude、DeepSeek、WorkBuddy などの Web 参照対応 AI にそのまま渡して質問できます。

## デモ動画と画面プレビュー

<a href="https://qrs.sven-li.com/media/qrs-launch-en.mp4">
  <img src="docs/assets/qrs-teaser-en-20s.gif" alt="QRS 20 秒プロダクトダイジェスト：因子検証、ローソク足トレード振り返り、日中ドローダウン比較（公開サンプル）" width="100%" />
</a>

> 音声付きの 88 秒公式デモ動画（フル版）：[English（MP4）](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · [中文版（MP4）](https://qrs.sven-li.com/media/qrs-launch-zh.mp4)

<img src="docs/assets/preview-backtest.png" alt="QRS 単一銘柄ローソク足コックピット：約定時凍結バンド、売買マーカー、売買根拠、収益・ドローダウン二段グラフ（公開サンプル）" width="100%" />

<img src="docs/assets/preview-portfolio.png" alt="QRS 複数銘柄 4 時間足ポートフォリオ振り返り：銘柄推移比較、日中・終値ドローダウン対照と売買位置特定（公開サンプル）" width="100%" />

<img src="docs/assets/preview-factor.png" alt="QRS 2 段コンパクト因子研究コックピット：候補ランキング、分位別累積 NAV、ロール Rank IC（公開サンプル）" width="100%" />

[マニュアルビューアのプレビュー](docs/assets/preview-docs.png)

## 4 つのコア概念と主な機能

| コア概念 | QRS における役割 |
| --- | --- |
| **戦略 · Strategy** | 売買ルール、ポジションサイズ管理、損切り・利確、複数因子の統合ロジック一式 |
| **因子 · Factor** | `available_at`（利用可能時刻）と統計検証を備えた、再利用可能な状態型・イベント型特徴量 |
| **実験 · Experiment** | コード、データバージョン、検証期間、パラメータ、取引コストを凍結し、並列比較を可能にする不変スナップショット |
| **運用 · Deployment** | ローカル模擬口座、ブローカー模擬口座、本番口座での継続実行管理（リリース版・発注権限を口座別に制御） |

現在実装されている主な機能：

- **約定から売買判断まで一目で遡及**：全画面ワークベンチで 3 段の高さ比率を自在に調整し、価格・口座ドローダウン・実際のポジションを同期比較できます。ローソク足上には戦略が発注時点で実際に参照した凍結チャネル・移動平均値を描画し、一時的な参考指標とは明確に区別します。
- **VN.py 主軸のルール共有とマルチエンジン照合**：デフォルトの売買・バックテスト基盤として **VN.py（VeighNa）** を再利用し、過去検証と継続運用で同一ルールを共有します。**MT5（MetaTrader 5）** などの外部エンジン結果も標準バンドル照合を通じて同一画面へ取り込めます。
- **公開因子カタログと拡張計算バックエンド**：定番因子に加え、公開仕様の **Alpha158**（158 項目）と **FactorMiner**（110 項目）を内蔵しています（**Alpha101** は [arXiv:1601.00991](https://arxiv.org/abs/1601.00991) を参照して Agent にワークスペース内で再現させられます。TradingView の公開 Pine 指標も Coding Agent に未来データ漏洩チェック付き Python 因子へ変換させ、評価・バックテスト・運用まで一貫再利用できます）。Polars、機械学習（LightGBM / scikit-learn）、PyTorch CUDA GPU も選択導入可能です。
- **未来データ漏洩を防ぐ統合データプール**：公開日足、ブローカーデータ、独自 CSV / Parquet の正式取り込みに対応（Excel は Agent 経由で変換取り込み）。時点対象銘柄群（Point-in-Time Universe）、履歴改訂の競合検知、ホット・ウォーム・コールドの階層ストレージ管理を備えています。
- **読み取り専用モニタリングと独立通知**：模擬・本番運用の Web 画面は厳格に読み取り専用を維持し、ライフサイクル・発注許可・監視健全性の 3 軸状態を表示します。入出金の影響を除いた収益率表示と実口座ベースのリスク管理を両立し、Feishu や Webhook による通知も選択利用できます。

## プロンプト例

指示の細かさは自由に選べます。短い依頼なら Agent が標準的なアウトオブサンプル分割と取引コストを補完し、詳細な指定があれば期間・フィルター・コスト条件を厳密に固定します。

- **人気指標や戦略の検証**：`TradingView でよく使われる SuperTrend と Squeeze Momentum を未来データ漏洩チェック付きの Python 因子に変換し、米国株のアウトオブサンプル期間で手数料とスリッページを含めて検証し、主なドローダウン箇所をまとめてください。`
- **シンプルな戦略テスト**：`SPY の日足で二重移動平均クロス戦略をバックテストし、パフォーマンスと主なドローダウン要因を分析してください。`
- **条件統制した比較実験**：`先ほどの戦略にボラティリティフィルターを追加し、元の実験と比較できるように残してください。2018〜2022 年で調整、2023 年以降をアウトオブサンプルとし、手数料・スリッページ込みでドローダウンと往復回転率を比べてください。`
- **因子評価**：`「過去 20 日リターンと上昇日の出来高増加」の組み合わせに米国株クロスセクション予測力があるか、因子として検証してください。`
- **独自データの取り込み**：`ローカルの data/futures_daily.xlsx を変換してデータプールへ取り込み、取引日の欠損や不連続をチェックしてください。`
- **模擬口座での継続監視**：`検証したトレンド戦略を模擬口座へ運用接続してください。まずは発注許可を停止したまま同期と約定記録を確認します。`
- **カスタム可視化と HTML レポート**：`比較グラフにドローダウン区間と月次リターンヒートマップを追加し、ブラウザで読める独立した HTML レポートを作成してください。`

## 独立ワークスペースによる分離

戦略コード、因子定義、実験計画、口座設定はプラットフォーム本体から分離された独自のローカル Git ワークスペースで管理されます。データ欠損、バージョン競合、実行時エラーは隠さずそのまま表面化させます。

## 主なクオンツ・AI トレード基盤との位置づけ

| プロジェクト | 主な焦点 | QRS との関係・違い |
| --- | --- | --- |
| **VN.py（VeighNa）** | アルゴリズム取引フレームワーク・ブローカーゲートウェイ | QRS がバックテストおよび継続運用の主基盤として再利用 |
| **Qlib** | 機械学習向けクオンツ投資研究基盤 | ML ワークフロー重視。QRS は Coding Agent 協業・不変実験契約・運用監視に注力（公開 Alpha158 カタログも同梱） |
| **RD-Agent** | 自律型因子・モデル研究開発 Agent | 独自自律ループを内蔵。QRS はモデル・クライアント中立でお好みの Coding Agent をそのまま活用可能 |
| **TradingAgents / Vibe-Trading** | マルチ Agent 意思決定シミュレーション・対話型取引ツール | 対話ベース運用に注力。QRS は時点データプール、厳密な帳簿照合、発注制御付き継続監視を重視 |
| **QRS** | **Coding Agent のためのクオンツ研究ワークスペース** | 金融ドメイン特化ハーネス（データプール、不変契約、内蔵 Skills、読み取り専用コックピット、発注ゲート） |

## よくある質問（FAQ）

- **QRS と VN.py の関係は？** VN.py は QRS が標準採用するバックテスト・継続実行フレームワークです。QRS はその上位に、未来データ防止データプール、実験凍結、因子統計、MT5 を含むマルチエンジン標準照合、読み取り専用画面、安全な運用制御層を提供します。
- **どの Coding Agent・モデルに対応していますか？** モデルおよびクライアント完全中立です。ローカルファイルの編集とコマンド実行ができる Agent（Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity 等）であれば `.agents/skills/` と `qrs` CLI からそのまま駆動できます。
- **未来データ漏洩（Look-ahead Bias）はどう防ぎますか？** 価格・財務・マクロ・構成銘柄データはすべてバージョン管理された `DataFeed` と `PITDataPanel` 経由で読み込まれ、行ごとの `available_at`、取引カレンダー、ラベル確定時刻を厳格に検証します。
- **戦略コードや口座認証情報は安全ですか？** すべてローカルの独立ワークスペースに保存され、外部クラウドへ送信されません。Web 画面は読み取り専用で、発注機能はデフォルトで無効です。

<details>
<summary><strong>開発者向け・CLI クイックリファレンス</strong></summary>

Python 3.13、`uv`、Git、および Node.js / `pnpm`（バージョンは `frontend/package.json` を参照）が必要です：

```bash
# 1. バックエンド導入（VN.py 拡張込み。データ・オフライン因子のみなら ./backend）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. オフライン合成サンプルを一括実行（因子評価 + VN.py バックテスト + ローカル模擬運用）
.venv/bin/python examples/classic_channel/run.py ./workspace
export QRS_WORKSPACE="$PWD/workspace"

# 3. Web 画面のビルドと起動（既定 http://127.0.0.1:16888）
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
.venv/bin/qrs api serve        # ターミナル 1（同じ QRS_WORKSPACE を指定）
pnpm --dir frontend start      # ターミナル 2（同じ QRS_WORKSPACE を指定）
```

選択可能な Python 追加機能：`vnpy`、`ibkr`、`data`、`research`、`ml`、`gpu`、`full`。全コマンド詳細は `qrs --help` を参照してください。

</details>

## 謝辞とライセンス

QRS の主要な売買基盤が依拠する **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** のメンテナー・コントリビューターおよびエコシステムの皆様に深く感謝いたします。その他の依存・謝辞は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) に記載しています。

QRS の独自コードおよびドキュメントは [AGPL-3.0-only](LICENSE) ライセンスで公開しています。その他のライセンス形態については [COMMERCIAL.md](COMMERCIAL.md) をご覧ください。

> **免責事項**：学術交流のみを目的としています。いかなる組織、機関、個人の見解や立場を代表するものではなく、投資助言や法的助言を構成するものではありません。

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-ja?name=Sven-LI-sankyuu-qrs-readme-ja&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS Japanese README visits" height="36" />
  </a>
</p>
