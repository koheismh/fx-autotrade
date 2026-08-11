# MT5 Bid/Askティック・エクスポート

## 目的

`mt5/ExportBidAskTicks.mq5`は、MetaTrader 5のブローカー・ティック履歴からBid/Askをそのまま取得し、Phase 2のPythonデータパイプライン向けUTF-8 CSVに搬出する読み取り専用スクリプトです。注文送信、ポジション操作、EAの自動売買は行いません。

MT5の`CopyTicksRange`は開始・終了とも包含するため、スクリプトの入力は半開区間`[InpUtcFrom, InpUtcToExclusive)`と定義しています。これを1〜24時間の非重複区間に分割し、各区間の終了を「次の開始ミリ秒 - 1」とすることで、包含境界の重複を防ぎます。

## インストール

1. MetaTrader 5で「ファイル → データフォルダを開く」を選びます。
2. `MQL5/Scripts/fx-autotrade/`を作成し、`mt5/ExportBidAskTicks.mq5`をコピーします。MQL5の種別ごとの配置先は[MetaEditor公式ヘルプ](https://www.metatrader5.com/en/metaeditor/help/structure)で確認できます。
3. MetaEditorでファイルを開き、`F7`でコンパイルします。Errorsタブが`0 errors, 0 warnings`であることを確認します。公式のコンパイル手順は[Compilation](https://www.metatrader5.com/en/metaeditor/help/development/compile)にあります。
4. MT5のNavigatorを更新し、`Scripts/fx-autotrade/ExportBidAskTicks`を対象銘柄のチャートへドラッグします。スクリプトはコンパイル後に実行するというMQL5の動作は[Program Running](https://www.mql5.com/en/docs/runtime/running)を参照してください。

## 実行パラメータ

| パラメータ | 意味 | 安全側の既定値 |
| --- | --- | --- |
| `InpSymbol` | MT5上の完全な銘柄名。空欄ならチャート銘柄 | 空欄 |
| `InpUtcFrom` | 含むUTC開始時刻 | `YYYY.MM.DD HH:MM:SS` |
| `InpUtcToExclusive` | 含まないUTC終了時刻 | `YYYY.MM.DD HH:MM:SS` |
| `InpOutputDirectory` | MT5ファイルサンドボックス内の相対パス | `fx-autotrade\raw` |
| `InpUseCommonFolder` | 共通の`Terminal/Common/Files`へ出力 | `true` |
| `InpOverwrite` | 同名の完了ファイルを上書き | `false` |
| `InpChunkHours` | `CopyTicksRange`一回の最大時間幅 | 6時間 |
| `InpCopyRetries` | 同一区間の履歴同期・取得再試行 | 3回 |
| `InpMaxRangeDays` | 意図しない長期取得の防止 | 1日 |
| `InpMaxTicks` | 意図しない巨大ファイルの防止 | 500,000件 |

入力文字列は「UTCの暦」として厳密に解釈し、epoch millisecondsへ変換します。MQL5の`datetime`は1970-01-01からの秒数であることは[Datetime Type](https://www.mql5.com/en/docs/basis/types/integer/datetime)、MT5がティック時刻をUTCで保持することは[Python `copy_ticks_range`公式参照](https://www.mql5.com/en/docs/python_metatrader5/mt5copyticksrange_py)に明記されています。PCのローカル時刻やブローカーサーバー時刻への手動オフセットは加えません。

既定ではUTC日ごとに分割搬出します。長期範囲を一つの巨大ファイルにせず、各日の完成pairを個別datasetとして取り込み、後続の研究段階で検証済みデータだけを時系列結合します。

`InpSymbol`がMarket Watchで未選択の場合、履歴取得のため`SymbolSelect(symbol, true)`で一時的に追加し、終了時に元の選択状態へ戻します。チャート、ポジション、依存銘柄などの理由でMT5が解除を拒否した場合はJournalに警告します。[SymbolSelect公式仕様](https://www.mql5.com/en/docs/marketinformation/symbolselect)の通り、この操作は売買注文やポジション変更ではありません。

### 実行例

OANDA MT5上の銘柄名が`USDJPY` で、2026-07-01 UTCの1日分を取得する例です。実際の銘柄名はMarket Watchで確認してください。ブローカーによってサフィックスがあります。

```text
InpSymbol          = USDJPY
InpUtcFrom         = 2026.07.01 00:00:00
InpUtcToExclusive  = 2026.07.02 00:00:00
InpOverwrite       = false
```

実行中はExperts/Journalに区間ごとの取得件数が出ます。`EXPORT COMPLETE`が表示されたときだけ、`.partial`のない最終CSVを取り込み対象にします。

## 出力先

- `InpUseCommonFolder=true`: `<TERMINAL_COMMONDATA_PATH>/Files/<InpOutputDirectory>/`
- `InpUseCommonFolder=false`: `<TERMINAL_DATA_PATH>/MQL5/Files/<InpOutputDirectory>/`

`FileOpen`/`FileMove`はMT5のファイルサンドボック外へ書き込めません。ファイル制約、`FILE_COMMON`、CSVモードの仕様は[FileOpen](https://www.mql5.com/en/docs/files/fileopen)、一時ファイルからのリネームは[FileMove](https://www.mql5.com/en/docs/files/filemove)を参照してください。

ファイル名は次の2つです。

```text
<prefix>_<symbol>_<from>Z_<to-exclusive>Z_ticks.csv
<prefix>_<symbol>_<from>Z_<to-exclusive>Z_symbol_spec.csv
```

書き込み中は名前の末尾が`.partial`です。取得、検査、flush、closeの完了後にのみ最終名へ移動します。同名の最終ファイルがあると既定で中止し、追記は行いません。

## ティックCSV仕様

先頭にrawとsymbol-specを結合する一意な`export_id`行、その次に厳密な5列ヘッダーを書きます。

```csv
fx_autotrade_export_id,mt5-<safe-id>
timestamp_msc,timestamp_utc,bid,ask,flags
```

同じ`export_id`をsymbol-specにも保存します。Python側は一致しない組み合わせを、件数や時刻が同じでも拒否するため、別銘柄・別サーバーのファイルを誤って組み合わせられません。

| 列 | 内容 |
| --- | --- |
| `timestamp_msc` | `MqlTick.time_msc`。1970-01-01基準のミリ秒 |
| `timestamp_utc` | `timestamp_msc`から生成した`YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `bid` | `MqlTick.bid`。ブローカーの`SYMBOL_DIGITS`で文字列化 |
| `ask` | `MqlTick.ask`。ブローカーの`SYMBOL_DIGITS`で文字列化 |
| `flags` | `MqlTick.flags`の十進整数 |

`COPY_TICKS_ALL`を使います。[MqlTick公式仕様](https://www.mql5.com/en/docs/constants/structures/mqltick)によると、Bidだけが変化したティックでもAskには直前値が入るため、各行はその時点の完全なBid/Askペアです。`flags`により実際に変化したフィールドを後から判定できます。

`CopyTicksRange`は過去から現在の順で返し、両端を含みます。仕様と履歴タイムアウト、バッファ、メモリエラーは[CopyTicksRange](https://www.mql5.com/en/docs/series/copyticksrange)に定義されています。本スクリプトは各区間で`GetLastError()==0`の完全取得だけを採用し、部分結果を捨てて再試行します。

時刻は非減少を検査します。隣接区間は1msも重ならないため、分割取得に由来する重複はありません。ただし、MT5原本に同一`time_msc`の複数ティックがある場合は、市場データを改変しないため原順序で全件保存します。

## 銘柄仕様CSV

ロング形式のCSVで、ヘッダーは次の通りです。

```csv
key,type,value,status,error_code
```

`status=ok` と`status=error`を持つため、正当な数値`0`と取得不能を区別できます。主なキーは次の通りです。

- 出所: `schema_version`, `exporter_version`, `export_id`, `captured_at_utc`, `broker_company`, `server`, `symbol`
- 価格: `digits`, `point`, `tick_size`, `tick_value`, `tick_value_profit`, `tick_value_loss`
- 契約・数量: `contract_size`, `volume_min`, `volume_step`, `volume_max`
- 証拠金: `margin_initial`, `margin_maintenance`, `currency_base`, `currency_profit`, `currency_margin`
- スワップ: `swap_mode`, `swap_long`, `swap_short`, `swap_rollover3days`
- 執行: `trade_mode`, `filling_mode`, `expiration_mode`, `stops_level`, `freeze_level`
- 取得監査: UTC範囲、ティック件数、異常Bid/Ask件数、先頭・末尾時刻、terminal build

属性の定義と`SymbolInfoInteger`/`SymbolInfoDouble`/`SymbolInfoString`の対応は[MQL5 Symbol Properties](https://www.mql5.com/en/docs/constants/environment_state/marketinfoconstants)が一次資料です。

## フェイルセーフと品質ゲート

次の場合は最終ファイルを作らず、`.partial`を診断用に残して終了します。

- 日時形式・範囲・パスが不正
- 既定の最大日数または最大件数を超過
- 履歴同期タイムアウト、メモリ不足、履歴取得エラーが再試行後も解消しない
- MT5が返した時刻が指定範囲外または減少
- 0件（空データはPhase 2契約を満たさないため、常に未完了とする）
- 書き込み、flush、クローズ、リネームの完了前

Bid/Askが0以下、またはAsk < Bidの行は、生データの証拠保全のためフィルタしません。件数をsymbol-specに記録し、Journalに警告します。Python側の品質検査で隔離または拒否してください。

## 既知の実行環境制約

このリポジトリの開発環境にはMetaTrader 5/MetaEditorが導入されていないため、`EX5`の生成、実口座サーバーの履歴同期、OANDA/Rakutenの実ティック取得は未実行です。MetaEditorの公式CLIは次の形で構文検査できます。端末の実際のパスに置き換えてください。

```powershell
& 'C:\Program Files\<Broker MT5>\metaeditor64.exe' `
  /compile:'<MT5 data folder>\MQL5\Scripts\fx-autotrade\ExportBidAskTicks.mq5' `
  /s /log
```

CLIの`/compile`/`/s`/`/log`は[MetaEditor Integration with other IDEs](https://www.metatrader5.com/en/metaeditor/help/beginning/integration_ide)に記載されています。コンパイルと実口座履歴の取得は、MT5端末とブローカー接続が利用可能になった時点の次のゲートです。
