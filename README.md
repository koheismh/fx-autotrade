# fx-autotrade

FX自動売買を、再現可能なデータ・コスト込みバックテスト・未見データ・フォワードテストの順で検証するプロジェクトです。

現状は **Phase 1（backtest v0.1）完了、Phase 2のローカルデータ基盤完成、Phase 3のローカル統計検証基盤完成** です。Phase 3は合成データと既知ケースによる実装検証までであり、候補戦略の優位性を確認した段階ではありません。実OANDA MT5データでのPhase 2最終検証は、MT5端末の導入・接続待ちです。ライブ発注機能はまだ作らず、結果を信用できる検証基盤を段階的に作ります。高いバックテスト収益率そのものではなく、過剰最適化、実スプレッド、スリッページ、スワップ、証拠金、ロスカットを含めても残る優位性を採用条件にします。

## 現時点の方針

- 研究・統計検証：Python
- 主な実行候補：OANDA東京サーバー MT5スタンダードのMQL5 EA
- 第2ブローカー検証：楽天MT4のMQL4 EA（後続フェーズ）
- 最初の戦略候補：低回転トレンド／ブレイクアウト
- 補完候補：キャリー、通貨横断モメンタム
- 小額の挑戦候補：短期リバーサル
- 除外：マーチンゲール、無制限ナンピン、損失後のロット倍増、ストップなし運用

OANDA MT4は2026-11-27に提供終了予定のため新規実装対象から外します。楽天MT4は週次の手動password再発行・再loginが必要なので完全無人の主系にはせず、OANDA東京MT5スタンダードを主系とします。確認日と公式一次資料は [ブローカー実装制約](docs/BROKER_CONSTRAINTS_2026-08-05.md) に固定しています。

詳細は [開発・検証計画](docs/DEVELOPMENT_PLAN.md) と [段階別ロードマップ](docs/ROADMAP.md) を参照してください。

## Phase 1で実装済み

- UTC Bid/Ask OHLCの厳格なCSV検証
- 確定バーのシグナルを次バー始値で約定
- スプレッド、スリッページ、手数料を含むDecimal会計
- ストップ、ギャップ、証拠金ロスカット、負残高
- リスクベースのロット切り捨てと証拠金審査
- バー内のストップ・証拠金・最大DDの競合処理と不可逆な取引停止
- 固定50桁Decimalコンテキストによる実行環境非依存の会計
- 資産曲線、取引台帳、拒否注文、JSON指標の出力
- 配線確認用の移動平均クロス
- 因果性、価格、コスト、リスク、決定性を検証する自動テスト

詳細なスコープとイベント順序は [Phase 1実装仕様](docs/PHASE1.md) を参照してください。

## Phase 2でローカル実装済み

- MT5 `CopyTicksRange`用の読み取り専用Bid/Ask exporter
- 楽天MT4の読み取り専用ライブBid/Ask collector（コンパイル済み、実配信収集待ち）
- tick CSVと銘柄仕様CSVの厳格な相互検証
- Unix epoch UTC境界でのBid/Ask OHLC集約
- 内部・取得区間境界の欠損、同一ms、異常spreadの品質レポート
- raw、normalized、quality、symbol-specのSHA-256不変保存
- broker、server、symbol、timeframeを固定するcanonical manifest
- 改変検出用のCLI `data verify`
- 品質ゲートを自動処理できる終了コード0／1／2

仕様と残る外部ゲートは [Phase 2市場データ基盤](docs/PHASE2.md)、MT5操作は [MT5データ搬出手順](docs/MT5_DATA_EXPORT.md)、楽天MT4 collectorの導入・運用は [楽天MT4ライブBid/Ask収集手順](docs/MT4_DATA_COLLECTION.md) を参照してください。Python基準シグナルとMT5上の完成バーシグナルを照合する読み取り専用probeは [MT5 Signal Probe](docs/MT5_SIGNAL_PROBE.md) に記載しています。

## Phase 3でローカル実装済み

- 末尾ホールドアウトと、その直前のlabel leakage防止purge
- rolling／anchored Walk-forwardのtrain、purge、test、embargo分割
- 非年率Sharpeの標本統計、PSR、DSR
- 同期収益行列を使うCSCV-PBO
- centered stationary bootstrapによるWhite Reality Check
- 同時刻の列間依存を保持する10,000経路既定のポートフォリオrisk bootstrap
- 候補別DSR、PBO、Reality Check、portfolio riskを一括する診断専用Python API
- strictな同期収益行列CSVと、全事前登録trialを照合して評価する`research evaluate-registry` CLI
- canonical JSONとSHA-256に基づくローカル単一writer用trial registry
- 試行登録、終端結果、registry検査、分割計画の`research` CLI

統計APIの数式・前提、return matrix CSV、CLI例、自動テスト範囲、trial registryの保証限界は [Phase 3統計検証基盤](docs/PHASE3.md) を参照してください。trial registryのhashは電子署名ではなく、registry全体の削除や権限を持つ攻撃者の再hashを検出できないため、実戦略の選抜前に外部inventory／backupの運用が別途必要です。

## 必要環境

- Python 3.11以上
- 実行時の外部Pythonパッケージなし

## セットアップとテスト

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python -m unittest discover -s tests -t . -v
```

## 合成データでの実行

```powershell
.venv\Scripts\fx-autotrade backtest `
  --data tests/fixtures/usdjpy_bid_ask.csv `
  --config configs/baseline.toml `
  --output-dir artifacts/baseline
```

出力は `trades.csv`、`equity.csv`、`rejections.csv`、`metrics.json` です。`metrics.json` には入力データと設定ファイルのSHA-256、解決済み全設定、イベント規則も保存します。

## MT5データfixtureの取り込み

```powershell
.venv\Scripts\fx-autotrade data ingest-mt5 `
  --ticks tests/fixtures/mt5_ticks.csv `
  --symbol-spec tests/fixtures/mt5_symbol_spec.csv `
  --store artifacts/datasets `
  --timeframe-seconds 60
```

成功時のJSONに`dataset_id`と4成果物のハッシュが出る。品質が`review`または`fail`の場合も証拠は保存するが、終了コード2として次工程を停止する。

## 次の完成単位

外部ゲートとしてOANDA MT5を導入し、実サーバーの短期データでexporterと読み取り専用signal probeをコンパイル・実行します。続いて品質検査、Pythonとのシグナル照合、再取得時のデータ版再現性を確認します。その後、dataset ID、分割計画、全試行family、seed、採否条件をtrial registryへ事前登録してPhase 4の戦略比較へ進みます。認証情報の入力、外部口座接続、発注、資金移動は自動実行しません。

合成fixtureと基準戦略の損益は、売買の配線確認だけを目的としています。統計的優位性や将来収益を示しません。

> このプロジェクトは利益や元本を保証しません。FXでは急変・窓開け・約定ずれにより、ロスカット後でも預託額を超える損失が発生し得ます。
