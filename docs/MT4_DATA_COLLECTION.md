# 楽天MT4・ライブBid/Ask収集

更新日: 2026-08-05  
対象: `mt4/CollectBidAskTicks.mq4`  
性質: 読み取り専用のライブ収集EA（発注・変更・取消APIなし）

## 位置づけ

このEAは、楽天MT4でチャート銘柄の到着済みBid/Askを継続保存し、第2ブローカーでの再現性確認に使う補助データ源である。MT4にはMT5の`CopyTicksRange`に相当する履歴ティック取得手段がなく、後述の時刻精度とイベント欠落の制約もある。そのため、OANDA MT5のbroker-native tick履歴を主データとし、楽天MT4データを同一データセットへ混ぜない。

収集EAには`OrderSend`、`OrderModify`、`OrderClose`などの取引関数が存在しない。AutoTradingを無効のままにしても、取引要求を送らないこのEAの収集処理は動作できる。DLLもWeb APIも使わない。

## 確認済みのローカル環境

- Rakuten MetaTrader 4 terminal build: `1441`（2025-05-29）
- MetaEditor: `C:\Program Files (x86)\Rakuten MetaTrader 4\metaeditor.exe`
- MetaEditor file/product version: `5.0.0.2415`

2026-08-05に、楽天MT4と同じインストールに属するMetaEditor 5.0.0.2415で実コンパイルし、`0 errors, 0 warnings`を確認済みである。

## 導入と開始

1. 楽天MT4で `ファイル > データフォルダを開く` を選ぶ。
2. `MQL4\Experts\fx-autotrade\` を作り、`mt4\CollectBidAskTicks.mq4`をコピーする。
3. 上記MQ4を楽天MetaEditorで開き、F7でコンパイルする。`0 errors, 0 warnings`を確認する。
4. MT4のNavigatorを更新し、収集対象銘柄のチャートへEAを1つだけ配置する。
5. `Experts`ログに次が出ることを確認する。

```text
READ-ONLY MODE: no order or position API is present in this EA.
```

6. 数分後にtick CSVが増え、Bid/Askがチャート表示と概ね一致することを確認する。

1つのEAインスタンスが扱うのは、配置したチャートの`Symbol()`だけである。複数銘柄は銘柄ごとのチャートへ1つずつ配置する。同じ銘柄で2つ起動すると排他ロックにより後から起動した側が失敗する。

## 主な入力値

| 入力 | 既定値 | 意味 |
| --- | ---: | --- |
| `InpOutputDirectory` | `fx-autotrade\raw` | MT4ファイルsandbox内の相対ディレクトリ |
| `InpFilePrefix` | `mt4` | 安全なファイル名へ正規化する接頭辞 |
| `InpUseCommonFolder` | `true` | 全MetaTrader共通の`Common\Files`を使う |
| `InpResumeExisting` | `true` | 既存UTC日ファイルを検査・復旧して追記する |
| `InpFlushEveryTicks` | `10` | この件数ごとに明示flushする |
| `InpMaxRecoveryRows` | `2,000,000` | 起動時に復旧する最大行数 |
| `InpMaxFileBytes` | `536,870,912` | UTC日ファイルの安全上限（512 MiB） |
| `InpMaxResumeClockSkewMs` | `5,000` | 保存済み時刻が現在UTCより先行できる最大値 |
| `InpStaleFinalizeLookbackDays` | `31` | 起動時に過去のactive dayを探して確定する日数 |
| `InpAllowStrategyTester` | `false` | testerの擬似tickを誤収集しないため既定で拒否 |

`InpOutputDirectory`は絶対パス、`..`、ドライブ指定、改行、Windowsの予約記号を拒否する。既定の`InpUseCommonFolder=true`では、実体は概ね次で確認できる。

```text
TerminalInfoString(TERMINAL_COMMONDATA_PATH)\Files\fx-autotrade\raw
```

`false`の場合は、その楽天MT4データフォルダ配下の`MQL4\Files\fx-autotrade\raw`となる。

## 出力ファイル

UTC日単位で作成する。銘柄名とprefixの英数字、`-`、`_`以外は`_`へ変換する。収集中は必ず`.partial`であり、次のUTC日の最初のtickを受けた時に前日を再検証・集計して最終名へ確定する。

```text
mt4_<company>_<server>_<symbol>_<YYYYMMDD>_ticks.csv.partial
mt4_<company>_<server>_<symbol>_<YYYYMMDD>_symbol_spec.csv.partial
mt4_<company>_<server>_<symbol>_<YYYYMMDD>_ticks.csv
mt4_<company>_<server>_<symbol>_<YYYYMMDD>_symbol_spec.csv
mt4_<company>_<server>_<symbol>_collector.lock
```

通常のEA停止、端末終了、通信断では当日を完成扱いにせず、`.partial`のまま残す。再開時は同じファイルを検査して追記する。ヘッダーだけでtickが0件だったUTC日は完成ファイルにせず、空の`.partial`を残す。

会社名とserver名をファイル名・lock・export IDへ含め、口座serverを切り替えた時に同じ銘柄ファイルへ追記しない。さらに既存active spec内の`broker_company`、`server`、`symbol`、`export_id`を現在接続先と完全比較する。会社名またはserver名が取得できない状態では起動しない。

端末がUTC日境界で停止していた場合は、次回起動時に過去31日を古い順に調べ、見つかったtick `.partial`を同じ確定処理へ通す。31日超の停止を扱う場合は、起動前に`InpStaleFinalizeLookbackDays`を必要な日数へ増やす（安全上限3650日）。

### Tick CSV

schema v2では、1行目がtick/specを結合するexport ID、2行目が従来と完全一致するtickヘッダーである。

```csv
fx_autotrade_export_id,mt4-Rakuten_Securities_RakutenFX-USDJPY-20260805
timestamp_msc,timestamp_utc,bid,ask,flags
```

同じexport IDをsymbol-specの`export_id`行へ書く。形式は`mt4-<safe-company/server>-<safe-symbol>-<YYYYMMDD>`で、ASCII英数字、`.`、`_`、`-`だけを用い128文字以内とする。

| 列 | MT4収集での意味 |
| --- | --- |
| `timestamp_msc` | 端末PCでの受信時刻の推定ミリ秒。broker/server event timeではない |
| `timestamp_utc` | 上記から生成する`YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `bid`, `ask` | 1回の`SymbolInfoTick()`で読んだ同一snapshot |
| `flags` | Bid変化=`2`、Ask変化=`4`をORした合成値。最初の行は`6` |

同一価格のイベントも別時刻なら削除しない。価格変化を伴わないtickは`flags=0`になり得る。異常値（非正、`ask < bid`）は証拠を失わないようCSVへ保存し、セッション終了ログの`invalid_quotes`で件数を通知する。研究利用前に品質ゲートで隔離する。

### Symbol-spec CSV

ヘッダー、schema v2の40キー、型、順序はPhase 2の厳格schemaに合わせる。`schema_version=2`で、`exporter_version`の直後にtick CSVと同一の`export_id`を置く。

```csv
key,type,value,status,error_code
```

MT4で取得できる項目は`SymbolInfoInteger/Double/String`の成否とエラーコードをそのまま記録する。次はMT4から同じ意味では取得できないため、空値、`status=error`、`error_code=9001`（not supported）とする。

- `tick_value_profit`, `tick_value_loss`
- `filling_mode`, `expiration_mode`

まだ収集中のUTC日では最終的な範囲・件数・品質集計が確定しない。`.partial` specでは次を空値、`status=error`、`error_code=9002`（live value unavailable）とする。

- `requested_from_utc`, `requested_to_exclusive_utc`
- `tick_count`, `invalid_bid_ask_count`, `inverted_spread_count`
- `duplicate_millisecond_count`, `first_tick_utc`, `last_tick_utc`

再開時の全検査で既存統計を復元し、その後は保存成功した各tickごとに件数・非正価格・逆転spread・最初と最後の時刻をメモリ上で更新する。日次確定時は全ファイルを再走査せず、flush/closeしてこの確定済み統計を最終specへ`status=ok`で書く。これにより、`OnTick`中に新tickを失うMT4の制約下で日付境界の停止時間を抑える。`requested_from_utc`と`requested_to_exclusive_utc`は、そのファイルのUTC日`[00:00:00, 翌日00:00:00)`である。

ただし、MT4で取得できない4つの取引仕様をMT5相当として補完しない。従って現状の厳格な`ingest-mt5`がcompleted specを拒否するのは正しい挙動であり、MT5 export metadataとして流用してはいけない。MT4専用取り込みポリシーでは、明示されたunsupported fieldだけを扱い分ける必要がある。未取得の取引仕様を推測して`ok`へ変えない。

## 追記、再開、クラッシュ復旧

起動時は次の順でfail-closedに処理する。

1. 銘柄単位のlock fileを共有許可なしで開き、別writerを排除する。
2. 既存active tick CSV（`.partial`）を読み取り専用で開き、サイズ上限、export ID結合行、完全一致ヘッダーを確認する。
3. 先頭から`.recovering`へcanonical形式で再構築する。
4. UTC日、UTC文字列表現、列数、数値形式、flags、時刻の狭義単調増加を確認する。
5. 連続する完全一致行だけを重複として1行へ畳む。
6. LFまで完結していない最終行だけは、クラッシュ中の不完全writeとして破棄できる。末尾がCRだけの場合も未完了である。
7. 改行済みの破損行、UTC日違い、時刻逆行、または破損行より後にデータがある場合は、中間破損として停止する。後続の正常そうな行をまとめて捨てて復旧したことにはしない。
8. 修復不要なら検証用`.recovering`だけを削除し、原本を置換しない。修復が必要なら、まず原本を一意な`.recovery_backup_*`へ移してから`.recovering`を昇格する。2段目が失敗したらbackupを原名へ戻す。成功後もbackupは証拠として保持する。
9. 検証後のファイルを、他writerとの共有なし・readerとの共有ありで追記オープンする。

新規active fileも`.recovering`へ結合行とヘッダーを書いて閉じてから、`.partial`名へ上書きなしで移動する。UTC日が進むと、前日のwriterをflush/closeし、保持済み統計から完成specを作る。完成specを最終名へ移した後、完成tickを最終名へ移す。最終tick名を公開のcommit markerとし、下流は同じ日の最終tickと最終specが両方あり、export IDが一致する場合だけ扱う。

2ファイルを1回のOS操作で原子的にrenameすることはできない。EAは2回目のmoveに失敗した場合にspecを`.partial`へ戻す。その間に端末プロセスや電源が失われて「final spec + partial tick」だけが残った場合は、次回起動時にその厳密な組合せだけを認識し、specを`.partial`へ戻して検査・確定をやり直す。それ以外の混在状態は推測修復せず停止する。

lock fileはクラッシュ後に名前だけ残ることがあるが、排他を成立させるのは開いているOS file handleである。プロセス終了後の古いlock fileは次回起動時に再利用され、手動削除は不要である。

通常は10tickごと、または1秒timerの早い方でflushする。端末異常終了時には最後の未flush分を失う可能性があり、電源断やストレージ障害まで完全に保証するものではない。`InpFlushEveryTicks=1`は損失窓を縮める一方、同期I/O時間が増え、MT4の`OnTick`欠落リスクを高め得る。既定値を変更するときは実測する。

書込み失敗、時計の大幅後退、時刻順序の破壊、UTC日の逆行、file上限到達、復旧・日次確定失敗では、EAはファイルを閉じて自身を停止する。壊れた状態で収集を続行しない。

## MT4固有の重要な限界

### 1. native millisecond timestampがない

MT4の`MqlTick`には`time`（秒）、`bid`、`ask`、`last`、`volume`しかなく、MT5の`time_msc`はない。このEAは`TimeGMT()`のUTC秒を`GetTickCount()`で補間し、同値・逆行時に`+1 ms`として狭義単調増加を維持する。

この下3桁は受信順を安定して表すための推定値であり、1 ms精度の市場イベント時刻ではない。基礎となる`TimeGMT()`も端末PCの時計とDST設定に依存する。Windowsの時刻同期を有効にし、収集中に手動で時計を変更しない。保存済み時刻または動作中の時刻が現在UTCより5秒超先行すると停止する。

### 2. native tick flagsがない

MT4の`MqlTick`にはMT5の`flags`がない。`2`と`4`は前回保存したBid/Askとの比較で合成した互換値であり、brokerが配信したnative flagではない。

### 3. 全tickを保証できない

`OnTick`はEAを配置したチャート銘柄だけで発生する。また、MT4公式仕様では`OnTick`実行中に新しいtickが到着しても、その新イベントは無視される。`SymbolInfoTick()`は呼出時点の最新snapshotを返すだけで、失われたイベントの履歴を埋めない。同期file I/O、重いindicator、端末負荷を避けても完全性の保証にはならない。

したがって、このCSVでサブ秒スキャルピングの約定可能性や全tick到着率を断定しない。楽天側での価格水準・spread・時間帯傾向の補助比較に使い、高精度の履歴検証はMT5 exporterを使う。

### 4. backfillできない

EAを停止していた期間、通信断、ログアウト中のtickは復元されない。再接続後は新しく届くtickから再開する。日次ファイルの行が連続していても、営業時間内の無欠損を意味しない。

## 運用確認チェック

- MetaEditor compileが`0 errors, 0 warnings`
- 1銘柄1EAであり、同じ銘柄の二重writerがない
- `Experts`ログにread-only宣言と出力先がある
- OS UTC時刻が同期している
- tick CSVヘッダーが完全一致する
- 数分間のBid/Askがチャートと概ね一致する
- EAを外して再配置した後、既存ファイルが復旧され末尾へ追記される
- `.recovering`、`.partial`を入力として取り込んでいない
- 同じUTC日のfinal tickとfinal specが両方ある
- completed fileをコピーまたはarchiveしてから研究用処理へ渡す
- MT4データをMT5/OANDA dataset IDへ混ぜていない

## 公式仕様

- [MqlTick（MT4の構造体にtime_msc/flagsがない）](https://docs.mql4.com/constants/structures/mqltick)
- [SymbolInfoTick](https://docs.mql4.com/marketinformation/symbolinfotick)
- [イベント処理・OnTick](https://docs.mql4.com/en/basis/function/events)
- [イベント発生規則（OnTick実行中の新tickは無視）](https://docs.mql4.com/runtime/event_fire)
- [TimeGMT](https://docs.mql4.com/dateandtime/timegmt)
- [GetTickCount](https://docs.mql4.com/common/gettickcount)
- [Symbol Properties](https://docs.mql4.com/constants/environment_state/marketinfoconstants)
- [FileOpenとfile sandbox](https://docs.mql4.com/files/fileopen)
- [FileSeek](https://docs.mql4.com/files/fileseek)
- [FileFlush](https://docs.mql4.com/files/fileflush)
- [FileMove](https://docs.mql4.com/files/filemove)
- [FileReadString](https://docs.mql4.com/files/filereadstring)
- [FileWriteString](https://docs.mql4.com/files/filewritestring)
