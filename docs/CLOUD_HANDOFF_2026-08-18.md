# Cloud-PC handoff: MT5 signal and data gate

対象リポジトリ: `https://github.com/koheismh/fx-autotrade.git`

## 目的

クラウドPCのOANDA MT5環境で、ローカル実装をコンパイル・読み取り専用実行し、
Pythonとのシグナル一致とPhase 2実データ取得の可否を確認する。

## 今回の範囲

1. `mt5/ExportBidAskTicks.mq5`をMetaEditorでコンパイルする。
2. `mt5/CoreSignalProbe.mq5`をMetaEditorでコンパイルする。
3. CoreSignalProbeをデモまたは読み取り専用のチャートで短時間実行する。
4. OANDA MT5の短い履歴範囲を、既存のexporterで取得する。
5. コンパイル結果、terminal build、broker server、symbol、timeframe、
   出力ファイル名、エラーを記録する。

## 禁止事項

- OANDA/Rakutenの認証情報をリポジトリ、ログ、チャットへ保存しない。
- 資金移動、発注、EAの自動売買許可、既存ポジションの変更を行わない。
- `CoreSignalProbe`は発注機能を持たないが、既存の別EAやAutoTrading設定を変更しない。
- 出力済みファイルを上書きしない。`CoreSignalProbe`は毎回新しい
  `InpFilePrefix`を使用する。
- `git reset --hard`、`git checkout --`、再帰削除を行わない。

## 最初の確認

```powershell
git status --short
git log -1 --oneline
Get-ChildItem -Recurse -Filter "*.mq5"
```

MetaEditorでエラーが出た場合は、コードを推測で修正せず、エラー行・全文・
terminal buildを記録して停止する。

## CoreSignalProbeの確認

- `InpTimeframe=PERIOD_H4`
- `InpFastPeriod=3`
- `InpSlowPeriod=8`
- `InpAllowShort=true`
- `InpOutputDirectory`は事前にMT5のファイルsandbox内へ作成する。
- `InpFilePrefix`は実行ごとに一意にする。
- 出力timestampは`timestamp_server`であり、UTCと仮定しない。

出力CSVのsignal列は、完成バーだけを使った`-1/0/1`の移動平均シグナルである。
比較時は同じ銘柄、時間足、期間、完成バー順序、fast/slow期間を使用する。

## 成果物

- `ExportBidAskTicks.mq5`のcompile結果
- `CoreSignalProbe.mq5`のcompile結果
- exporterのtick CSVとsymbol-spec CSV
- CoreSignalProbeのsignal CSV
- terminal build、server、symbol、timeframe、期間、エラーの記録

成果物を取得したら、ローカルPCへ戻り、Phase 2品質ゲートとPython照合を実行する。
このhandoffの作業完了後はPhase 4の戦略探索やparameter tuningへ進まず停止する。
