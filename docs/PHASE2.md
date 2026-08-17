# Phase 2：市場データ基盤 実装仕様

更新日：2026-08-05  
状態：ローカル実装・合成fixture検証完了、実ブローカー取得は外部ゲート

## 目的

Phase 2は、戦略の収益性を探す前に「どのブローカー、どのサーバー、どの銘柄、どの取得範囲の価格を使ったか」を再現可能にする段階である。MT5のBid/Askティック原本、正規化バー、品質判定、銘柄仕様を一つの不変マニフェストへ結び、異なる価格源の混同と、都合の悪いデータの暗黙な除外を防ぐ。

このPhaseは発注を行わない。MQL5側も履歴と仕様の読み取り専用で、注文・建玉操作APIを含まない。

## データフロー

```text
MT5 CopyTicksRange
  -> 完了済みtick CSV + symbol-spec CSV
  -> 厳格な形式・UTC・件数・範囲の相互検証
  -> epoch UTC境界でBid/Ask OHLCへ集約
  -> 欠損・重複・スプレッド品質レポート
  -> SHA-256アドレスの不変ストア
  -> dataset manifest
  -> Phase 1 backtester
```

MT5からの搬出方法は [MT5 Bid/Askティック・エクスポート](MT5_DATA_EXPORT.md) を参照する。

## 入力契約

### Tick CSV

先頭のbinding行と、その次のヘッダー・列順は厳密に次の通りである。

```csv
fx_autotrade_export_id,<safe-id>
timestamp_msc,timestamp_utc,bid,ask,flags
```

- 同じ`export_id`がsymbol-specに存在しなければ取り込まない。
- `timestamp_msc`と`timestamp_utc`は同じUTC時刻でなければならない。
- 時刻は非減少。同一ミリ秒の原本ティックは順序を変えず保持する。
- Bid/Askは正、有限、`Ask >= Bid`でなければならない。
- 行の並べ替え、補間、重複削除は行わない。

### Symbol-spec CSV

```csv
key,type,value,status,error_code
```

キーと順序はschema v2で固定する。`export_id`、ブローカー会社、サーバー、銘柄、桁数、tick size/value、契約サイズ、数量刻み、証拠金、通貨、swap、三倍日、執行モード、取得要求範囲、件数、先頭・末尾時刻、terminal buildを含む。

Python側は次を相互照合する。

- tick件数
- 最初と最後のUTC時刻
- 同一ミリ秒の追加行数
- 取得要求の半開区間 `[from, to-exclusive)`
- 無効Bid/Ask、逆転スプレッドが0件であること
- `digits`から得るpointとspecの`point`が一致し、`tick_size`がpointの正の整数倍であること
- 全Bid/Askがspecの`tick_size`価格グリッド上にあること

## 正規化バー

- バー境界はUnix epochを基準にしたUTC固定境界。
- BidとAskを別々にOHLC化する。
- ティックがないバーを合成しない。
- 同一ミリ秒ティックは原順序でOHLCへ反映する。
- 出力はPhase 1の厳格な9列Bid/Ask CSV契約に一致する。

## 品質レポートとゲート

品質レポートには次を保存する。

- 入力件数、正規化バー数、先頭・末尾時刻
- 同一ミリ秒時刻と追加行数
- populated bar間の欠損
- 取得要求区間の先頭・末尾にある欠損バー
- 明示された週次休場窓と、それ以外の予期しない欠損
- spreadの最小、中央値、nearest-rank p95、最大、MAD
- `spread > median + multiplier * MAD`となるティック
- 既定100 pointを超える絶対spread（MADが0の一定巨大spreadも検出）
- raw、normalized、symbol-specのSHA-256
- broker、server、symbol、取得時刻、exporter/build

週末やメンテナンス時間は推測しない。`--weekend-window`を指定しない場合、すべての欠損を保守的に予期しない欠損として扱う。指定値は、対象サーバーについて別途確認したUTC休場窓だけを使用し、誤指定による長期間の欠損隠蔽を防ぐため最長72時間とする。

| gate | 条件 | CLI終了コード | 扱い |
| --- | --- | ---: | --- |
| `pass` | 予期しない欠損なし、MAD異常spreadなし | 0 | 次の検証へ利用可能 |
| `review` | 異常spreadあり、予期しない欠損なし | 2 | 証拠保存、採用前に確認 |
| `fail` | 内部または要求区間境界に予期しない欠損あり | 2 | 証拠保存、研究入力から隔離 |

形式破損、UTC不一致、順序逆転、無効価格、specとの件数不一致、保存済みハッシュ不一致は終了コード1のエラーとし、正常データセットとして登録しない。

## 不変データストア

```text
<store>/
  raw/<sha256>/payload.bin
  normalized/<sha256>/quotes.csv
  quality/<sha256>/report.json
  specs/<sha256>/snapshot.csv
  manifests/<dataset-id>.json
```

`dataset-id`は、4成果物のハッシュとサイズ、broker、server、symbol、timeframe、取得時刻、対象期間、行数、tool/schema versionを正規JSON化してSHA-256計算した値である。同じ入力・設定は同じIDになり、既存内容を上書きしない。`verify`はマニフェストを認証した後、サイズ上限付きで読み込んだ各成果物の同じbyte列を再ハッシュし、そのbyte列からバー・品質・出所を再計算する。ハッシュだけを作り直した意味改変や、検証直後の同長差し替えも成功扱いにしない。

これはローカル研究用の改変検出ストアであり、電子署名や外部監査台帳ではない。通常の同一PC上のwriter競合はno-overwrite commitで検出するが、ストア全体を変更できる攻撃者が内容とハッシュを同時に作り直す場合や、全記録を削除する場合までは証明できない。実運用では書込み主体を限定し、別媒体または外部の読取り専用inventoryへmanifest IDを定期保存する。

既定の1入力上限は64 MiB・250,000 tick・500,000 bar slot、実装上のhard上限は128 MiB・500,000 tick・2,000,000 bar slotである。上限を超える履歴はUTC日などの非重複区間へ分割する。Pythonでのobject化と品質集計はrawサイズの数倍のメモリを使うため、一括処理を目的に上限を引き上げない。

## CLI

### 取り込み

```powershell
.venv\Scripts\fx-autotrade data ingest-mt5 `
  --ticks path\to\export_ticks.csv `
  --symbol-spec path\to\export_symbol_spec.csv `
  --store artifacts\datasets `
  --timeframe-seconds 14400
```

対象サーバーの週次休場窓を確認済みの場合だけ、次の4値を追加する。

```powershell
--weekend-window <開始曜日0-6> <開始秒UTC> <終了曜日0-6> <終了秒UTC>
```

曜日は月曜0、日曜6。秒はその曜日のUTC 00:00:00からの秒数で、区間は半開区間である。

### 完全性検証

```powershell
.venv\Scripts\fx-autotrade data verify `
  --store artifacts\datasets `
  --dataset-id <64桁SHA-256>
```

### バックテストへの接続

取り込み時に出力されたmanifest JSONの`normalized.path`をストア直下から解決し、Phase 1の`--data`へ渡す。品質ゲートが`pass`であることと、直前の`data verify`成功を採用条件とする。

## 現在の検証範囲

- 合成MT5 fixtureによる正常、同一ms重複、異常spread、内部欠損、境界欠損を自動検証済み。
- 同一バイト列・同一設定で同じdataset IDになることを検証済み。
- artifact改変、manifest改変、パストラバーサル、空入力を拒否することを検証済み。
- MT5端末がこのPCに未導入のため、MQL5のEX5コンパイルとOANDAサーバーの実履歴取得は未実施。
- 実データでのbroker休場時間、DST、メンテナンス時間の確定は未実施。これらを推測値で通過させない。

## Phase 2の残る外部ゲート

1. OANDA MT5／MetaEditor 5を公式経路で導入する。
2. 読み取り専用exporterを`0 errors, 0 warnings`でコンパイルする。
3. デモ口座で短いUTC区間を取得し、件数、範囲、品質、ハッシュ再現性を確認する。
4. 月曜から翌月曜を含む期間で、実際の休場・メンテナンス窓を記録する。
5. 同じ期間を再取得し、差があれば履歴改訂として別dataset IDで保持する。

このゲートが終わるまで、Phase 2を実ブローカーデータについて完了とは判定しない。

### Python/MQL5シグナル照合の事前ゲート

`mt5/CoreSignalProbe.mq5`は、発注機能を持たない読み取り専用EAである。完成バーだけを使う移動平均基準シグナルをMT5上で記録し、Pythonの
`MovingAverageCrossStrategy`と信号列を比較する。これはMetaEditorでのコンパイルと短時間実行を必要とするため、クラウドPCで実施する。出力時刻はサーバー時刻であり、OANDAのUTC/DST条件を確認するまでUTCへ変換しない。
