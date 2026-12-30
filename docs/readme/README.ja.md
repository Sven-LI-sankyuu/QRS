<p align="center">
  🌐 <a href="../../README.md"><strong>🇨🇳 中文</strong></a> · <a href="README.en.md"><strong>🇺🇸 English</strong></a> · <strong>🇯🇵 日本語</strong> · <a href="README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="../assets/qrs-banner-light.svg" />
  <img src="../assets/qrs-banner-light.svg" alt="QRS · 自分の Agent と一緒にクオンツ研究を進める" width="100%" />
</picture>

<h1 align="center">QRS：自分の Agent と一緒にクオンツ研究を進める</h1>

<p align="center">
  <strong>Coding Agent</strong> のために構築されたオープンソース・ローカル実行型クオンツ研究ワークスペース · アーリープレビュー（中 / 英 / 日 / 韓 4 言語対応）
</p>

<p align="center">
  🌐 <a href="https://qrs.sven-li.com/en/"><strong>公式サイト</strong></a> ·
  📖 <a href="https://qrs.sven-li.com/docs/tldr/?lang=en-US"><strong>ドキュメント</strong></a> ·
  📦 <a href="https://qrs.sven-li.com/docs/data-sources/?lang=en-US"><strong>データソース</strong></a> ·
  <a href="https://raw.githubusercontent.com/Sven-LI-sankyuu/QRS/main/docs/assets/qrs-teaser-en-20s.webp"><strong>20 秒デモ</strong></a> ·
  🤝 <a href="../../CONTRIBUTING.md"><strong>貢献ガイド</strong></a>
</p>

<p align="center">
  <img src="../assets/qrs-teaser-en-20s.webp" alt="QRS 20 秒プロダクトダイジェスト：データの取り込み、人気指標の検証、ローソク足での約定確認、日中ドローダウンの比較（公開サンプル）" width="100%" />
</p>

---

## ひとことから始める

普段お使いの Coding Agent（**Claude Code**、**Codex**、**DeepSeek Harness**、**WorkBuddy**、**Cursor**、**Windsurf**、**OpenCode**、**Antigravity**）にそのまま次の一文を送ってください：

```text
https://github.com/Sven-LI-sankyuu/QRS をローカル環境にセットアップし、
同梱サンプルを一通り実行して Web 画面を起動し、実験結果を確認できるようにしてください。
```

同梱のオフライン合成サンプルは API キーやブローカー認証情報なしで因子評価・VN.py バックテスト・ローカル模擬運用まで動作します。戦略コード、独自データ、口座認証情報はすべて手元の独立ワークスペースに留まります。

> **分からない点はそのまま AI に質問**：公式サイト `https://qrs.sven-li.com` またはリポジトリ `https://github.com/Sven-LI-sankyuu/QRS` を ChatGPT、Claude、DeepSeek、WorkBuddy に渡して質問できます。

[DeepSeek Harness 研究プラグイン](../../integrations/deepseek-harness/README.md) では、インストール先の外に作業ディレクトリを用意し、更新後も同じディレクトリを使います。

---

## QRS でできること

- **市況**。チャートを1枚、2枚、4枚で表示し、銘柄や時間足を比較できます。ウォッチリストとレイアウトを保存し、気になる値動きがあれば表示期間と指標の設定をコピーして Agent に分析を依頼できます。
- **気になった戦略や人気指標を、自分の Agent ですぐ検証**：TradingView の公開指標や売買アイデアを未来データ防止付きの Python へ変換し、数分でアウトオブサンプルと手数料・スリッページ込みの真価を確認できます。
- **TradingView 同系のローソク足・指標振り返り**：TradingView Lightweight Charts を採用し、全画面集中モード、3 段パネル比率調整、日中・終値ドローダウン比較に対応。発注時点の凍結チャネルをローソク足に重ね描きし、各約定の売買根拠もワンクリックで確認できます。
- **ワンストップの指標・因子研究**：369 種の公開式（[論文](https://arxiv.org/abs/1601.00991)に基づき再現した **Alpha101**・**Alpha158**・**FactorMiner**）と定番因子を内蔵。分位別累積 NAV、往復回転率、ロール Rank IC を同画面比較でき、Polars・LightGBM / scikit-learn・PyTorch CUDA にも対応します。
- **無料・低コストの多市場データ基盤**：クオンツ研究で最も手間がかかるデータ収集・整形・未来データ防止を一括整理。合成サンプル、公開日足、Binance 履歴アーカイブ、独自 CSV / Parquet はキー不要で始められ、SEC 財務開示、FRED マクロ指標、Alpaca・Massive 分足と証券マスター、MT5 取込、IBKR へ段階拡張できます。4 段階監査とソース別プロキシ対応（[データソースと設定](https://qrs.sven-li.com/docs/data-sources/?lang=en-US)）。
- **検証から模擬・本番運用まで、すべてローカルで完結**：既定で **VN.py** を再利用し、**MT5** 外部バックテストの標準照合にも対応。Feishu / Webhook 通知を備え、運用 Web 画面は厳格な読み取り専用（発注は既定オフ）です。

---

## 画面プレビュー

<p align="center">
  <img src="../assets/preview-backtest.png" alt="QRS 単一銘柄ローソク足コックピット（公開サンプル）" width="100%" />
  <br />
  <sub>単一銘柄ローソク足振り返り：約定時凍結バンド、売買マーカー、売買根拠、収益・ドローダウン二段グラフ（公開サンプル）</sub>
</p>

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-portfolio.png" alt="QRS 複数銘柄 4 時間足ポートフォリオ振り返り（公開サンプル）" width="100%" />
      <sub>複数銘柄 4h ローテーション：推移比較、ワンクリック足種詳細と日中最大ドローダウン</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-factor.png" alt="QRS 2 段コンパクト因子研究コックピット（公開サンプル）" width="100%" />
      <sub>因子研究コックピット：候補ランキング、分位別累積 NAV、コスト控除比較、ロール Rank IC</sub>
    </td>
  </tr>
</table>

<p align="right"><sub>関連：<a href="../assets/preview-docs.png">マニュアルビューアのプレビュー</a></sub></p>

---

## プロンプト例

```text
# TradingView の人気指標を検証
TradingView の SuperTrend と Squeeze Momentum を未来データ防止付き Python 因子に変換し、
米国株アウトオブサンプルで手数料・スリッページ込みの実績と主なドローダウンを検証してください。
```

```text
# 条件統制したアウトオブサンプル比較
二重移動平均戦略にボラティリティフィルターを追加し、元の実験と並列比較してください。
2018〜2022 年で調整し、2023 年以降をアウトオブサンプルとして、
手数料・スリッページ込みのドローダウンと往復回転率を比較します。
```

```text
# 発注停止のまま模擬口座で継続監視
検証したトレンド戦略を模擬口座へ運用接続してください。
まずは発注許可を停止したまま同期と約定記録を確認します。
```

<details>
<summary>さらにプロンプト例を見る（単一銘柄テスト / 因子評価 / Excel 取り込み / 独立 HTML レポート）</summary>

- **シンプル検証**：`SPY の日足で二重移動平均クロス戦略をバックテストし、パフォーマンスと主なドローダウン要因を分析してください。`
- **因子評価**：`「過去 20 日リターンと上昇日の出来高増加」の組み合わせに米国株クロスセクション予測力があるか、因子として検証してください。`
- **独自データ取り込み**：`ローカルの data/futures_daily.xlsx を変換してデータプールへ取り込み、取引日の欠損や不連続をチェックしてください。`
- **カスタム HTML レポート**：`比較グラフにドローダウン区間と月次リターンヒートマップを追加し、ブラウザで読める独立した HTML レポートを作成してください。`

</details>

---

## 4 つのコアオブジェクトと位置づけ

曖昧な「Alpha」層を排し、4 つの直交オブジェクトで研究から運用までを一貫管理します：

| コアオブジェクト | QRS における役割 |
| --- | --- |
| **戦略 · Strategy** | 売買ルール、ポジション管理、損切り・利確、複数因子の統合ロジック一式 |
| **因子 · Factor** | `available_at`（利用可能時刻）と統計検証を備えた再利用可能な状態型・イベント型特徴量 |
| **実験 · Experiment** | コード、データバージョン、検証期間、パラメータ、取引コストを凍結する不変スナップショット |
| **運用 · Deployment** | 模擬・本番口座での継続実行管理（リリース版・発注権限を口座別に制御） |

<details>
<summary><strong>VN.py / Qlib / RD-Agent / TradingAgents との位置づけ比較</strong></summary>

| プロジェクト | 主な焦点 | QRS との関係・違い |
| --- | --- | --- |
| **VN.py（VeighNa）** | アルゴリズム取引フレームワーク・ブローカーゲートウェイ | QRS がバックテストおよび継続運用の主基盤として再利用 |
| **Qlib** | 機械学習向けクオンツ投資研究基盤 | ML ワークフロー重視。QRS は Coding Agent 協業・不変実験契約・運用監視に注力 |
| **RD-Agent** | 自律型因子・モデル研究開発 Agent | 独自自律ループを内蔵。QRS はモデル・クライアント中立で自分の Coding Agent を活用可能 |
| **TradingAgents / Vibe-Trading** | マルチ Agent 意思決定シミュレーション・対話型取引ツール | 対話ベース運用重視。QRS は時点データプール、帳簿照合、発注制御付き継続監視を重視 |
| **QRS** | **Coding Agent のためのクオンツ研究ワークスペース** | 金融特化ハーネス（時点データプール、不変契約、内蔵 Skills、TradingView コックピット、発注ゲート） |

</details>

<details>
<summary><strong>よくある質問（FAQ）</strong></summary>

- **QRS と VN.py の関係は？** VN.py は QRS の標準バックテスト・継続実行フレームワークです。QRS はその上位に未来データ防止データプール、実験凍結、因子統計、MT5 含むマルチエンジン照合、閲覧専用 UI、発注ゲートを提供します。
- **どの Coding Agent・モデルに対応していますか？** モデル・クライアント完全中立です。Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity 等から `.agents/skills/` と `qrs` CLI 経由で動作します。
- **未来データ漏洩はどう防ぎますか？** 全データは `DataFeed` と `PITDataPanel` を経由し、行ごとの `available_at`、取引カレンダー、ラベル確定時刻を厳格に検証します。
- **戦略コードや口座認証情報は安全ですか？** 戦略と秘密を含まない設定はローカル Git で管理できます。認証情報、元データ、実行記録は管理対象外です。運用画面は読み取り専用で、ブラウザーで表示設定を変更できます。

</details>

<details>
<summary><strong>開発者向け・CLI クイックリファレンス</strong></summary>

Linux ではリポジトリのルートで `scripts/web/start-web-stack.sh prepare` を実行し、続いて `scripts/web/start-web-stack.sh start` で起動できます。初回の準備時に新規ワークスペースへサンプルをコピーします。個別に導入してサンプルを実行する場合は、以下の手順を使ってください。

Python 3.13、`uv`、Git、Node.js / `pnpm`（バージョンは `frontend/package.json` を参照）が必要です：

```bash
git clone https://github.com/Sven-LI-sankyuu/QRS.git
cd QRS

# 1. バックエンド導入（VN.py 拡張込み。データ・オフライン因子のみなら ./backend）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. オフライン合成サンプルを一括実行
.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/local
export QRS_WORKSPACE="$PWD/workspaces/local"

# 3. Web 画面のビルドと起動（既定 http://127.0.0.1:16888）
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
.venv/bin/qrs api serve        # ターミナル 1（同じ QRS_WORKSPACE を指定）

# ターミナル 2（同じ QRS_WORKSPACE を指定）
export QRS_WORKSPACE="$PWD/workspaces/local"
cd frontend
pnpm start
```

最初の動作確認には上記の10営業日の例を使います。[オフラインの詳細例](../../workspaces/examples/quickstart_showcase/README.md) では、1年分の比較バックテスト、2因子の検証、14銘柄の入れ替え、一時停止で終了する模擬取引を実行します。数分以上かかります。新しい空のディレクトリを指定し、両サーバーで同じ設定を使って `workspaces/showcase/result.json` の各リンクを確認してください。

```bash
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

Python の追加機能は `vnpy`、`ibkr`、`data`、`research`、`ml`、`gpu`、`full` から選べます。コマンド一覧は `qrs --help` で確認できます。開発時にクローンごとに一度 `git config core.hooksPath .githooks` を実行すると、プッシュ時にローカルで簡易チェックが行われます。公式リポジトリではプルリクエストと `main` へのプッシュ時に全項目を検証します。個別の再確認には `python3 scripts/ci/pre_push.py --quick`、ローカル CI の全項目の実行には `bash scripts/ci/check-ci.sh all` を使います。

</details>

---

## リンク・謝辞・ライセンス

- **ドキュメント**：[公式サイト](https://qrs.sven-li.com/en/) · [クイックスタート（EN）](https://qrs.sven-li.com/docs/tldr/?lang=en-US) · [データソース（EN）](https://qrs.sven-li.com/docs/data-sources/?lang=en-US) · [アーキテクチャ（中国語）](https://qrs.sven-li.com/docs/system-architecture) · [導入ガイド（中国語）](../GettingStarted.md) · [Issues](https://github.com/Sven-LI-sankyuu/QRS/issues)

**[VN.py / VeighNa](https://github.com/vnpy/vnpy)** のメンテナー・エコシステムに感謝いたします（詳細は [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)）。QRS の独自コードおよびドキュメントは [AGPL-3.0-only](../../LICENSE) ライセンスで公開しています。商用ライセンスについては [COMMERCIAL.md](../../COMMERCIAL.md) をご覧ください。

> **免責事項**：学術交流のみを目的としています。いかなる組織、機関、個人の見解や立場を代表するものではなく、投資助言や法的助言を構成するものではありません。

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-ja?name=Sven-LI-sankyuu-qrs-readme-ja&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS Japanese README visits" height="36" />
  </a>
</p>
