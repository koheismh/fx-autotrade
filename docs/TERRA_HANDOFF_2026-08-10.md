# Terra向け作業引継ぎ指示書

作成日：2026-08-10  
対象workspace：`C:\Users\kojo_\OneDrive\ドキュメント\fx-autotrade`  
推奨モデル：GPT-5.6 Terra / reasoning `High`

## 1. この指示書の目的

このprojectは、100万円をrisk資金とするFX自動売買の研究・検証基盤である。ただし、高riskを理由に検証を省略しない。再現可能なdata、全試行の記録、未見holdout、cost込み検証、demo、最小額liveの順を崩さない。

今回のTerraの作業範囲は、**Phase 3のregistry連動評価CLIを完成させ、Phase 3をlocal完成状態へ閉じるところまで**とする。Phase 4の戦略探索、parameter tuning、OANDA接続、資金移動、発注は開始しない。完了条件に達したら停止して報告する。

credit節約のため、subagentは使わず、対象を広げない。既存実装を読み、必要最小限の差分で完成させる。

## 2. 現在の確定状態

2026-08-10に次を確認済みである。

- `python -m unittest discover -s tests -t .`：**206 tests passed、1 skipped**。
- skipはlocalにOANDA MT5／MetaEditor 5がないことに由来する外部環境testであり、失敗ではない。
- Git上はproject全体がuntrackedである。`git diff`では既存内容を確認できない。既存fileはすべてuser資産として扱い、削除・reset・checkout・一括置換をしない。
- package versionはまだ`0.2.0`である。
- Phase 1：single-instrument Bid/Ask backtesterのlocal実装・test完了。
- Phase 2：MT5 exporter、楽天MT4 collector、strict ingestion、quality gate、content-addressed storeのlocal実装完了。楽天MT4 collectorは実MetaEditorで`0 errors, 0 warnings`。OANDA MT5でのcompile・実data取得は未完の外部gate。
- Phase 3：holdout split、walk-forward purge/embargo、PSR/DSR、CSCV-PBO、White Reality Check、stationary bootstrap、portfolio risk、trial registry、統合評価APIを実装済み。
- `src/fx_autotrade/return_matrix.py`と`tests/test_return_matrix.py`は、直前のagentが通信errorになる前に作成した。full suiteには通っているが、完了報告を受け取れていないため、Terraが最初にcodeとtestをauditする。
- `docs/PHASE3.md`、`README.md`、`docs/ROADMAP.md`はPhase 3 local実装済みとして更新されている。ただし、registry連動評価CLIはまだ未実装なので、現状文書は統計計算をPython APIとして説明している。
- `docs/BROKER_CONSTRAINTS_2026-08-05.md`に最新確認済みbroker制約を記録済み。

主要file：

- `src/fx_autotrade/statistics.py`
- `src/fx_autotrade/validation.py`
- `src/fx_autotrade/registry.py`
- `src/fx_autotrade/evaluation.py`
- `src/fx_autotrade/return_matrix.py`
- `src/fx_autotrade/cli.py`
- `tests/test_statistics.py`
- `tests/test_validation.py`
- `tests/test_registry.py`
- `tests/test_evaluation.py`
- `tests/test_return_matrix.py`
- `tests/test_cli.py`
- `docs/PHASE3.md`
- `docs/ROADMAP.md`
- `README.md`

## 3. 絶対に変えない統計契約

既存code・test・独立auditで次を固定済みである。理由なく式や定義を変更しない。

- Sharpe ratioはすべて**非年率**。
- kurtosisはexcessではなく**Pearson kurtosis**（normal = 3）。
- DSRのnull trial Sharpe meanは`0.0`。候補Sharpeのempirical meanは説明用であり、DSR thresholdへ加えない。
- DSR用の候補Sharpe varianceは全候補を母集団とみなす`N`分母。candidate columnsを独立trialとして扱う仮定を出力に残す。
- 都合のよいcandidateだけをDSR/PBOへ渡してはならない。
- CSCV-PBOはcontiguous equal partitions、IS tieはlowest index、OOSはascending midrank、relative rankは`rank / (N + 1)`、`lambda <= 0`をoverfitと数える。
- White Reality Checkはstrategy別にmean-centerし、同じbootstrap indexで全列を同期再標本化し、plus-one p-valueを使う。
- portfolio bootstrapも同時刻の全列へ同じindexを使い、cross-section correlationを壊さない。
- final holdout直前にはlabel/holding horizon分のpurgeを置く。統合評価API/CLIはfinal holdoutを開封も採否判定もしない。
- 行列、row、column、combination、bootstrap work、JSON、file sizeの安全上限を維持し、巨大・無限入力はmaterialize前にfail closedとする。

原式の参照：

- [Deflated Sharpe Ratio原論文](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)
- [CSCV-PBO原論文](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)

## 4. 今回Terraが実装するもの

### Step 1：現状audit

変更前に以下を行う。

1. `git status --short`を確認する。
2. repository内の`AGENTS.md`があれば読む。
3. 上記主要fileを読む。PowerShellで日本語Markdownを読む場合は必ず`Get-Content -Encoding UTF8`を使う。
4. `return_matrix.py`が次のcontractを満たすかauditする。
   - headerは`timestamp,<candidate1>,<candidate2>...`
   - candidate 2以上、一意、trimmed、control/format characterなし
   - canonical UTC `Z` timestamp、strictly increasing
   - plain finite decimalのみ。指数、空白、NaN/Inf、quote、blank row、列過不足、不正UTF-8を拒否
   - file 64 MiB、line 1 MiB、row 500,000、column 10,000、cell 5,000,000以下
   - bounded streaming read、同じ読込みbyte streamのSHA-256、read後size整合
   - immutable resultとしてcandidate names、timestamps、returns、SHA-256、row countを返す
5. auditで明確な欠陥がある場合だけ修正し、回帰testを追加する。

### Step 2：`research evaluate-registry` CLI

`src/fx_autotrade/cli.py`へ、registryに事前登録された全candidateを一括診断するcommandを追加する。

想定interface：

```powershell
fx-autotrade research evaluate-registry `
  --registry artifacts\research\campaign-001 `
  --returns artifacts\research\campaign-001\development_oos_returns.csv `
  --output artifacts\research\campaign-001\evaluation.json
```

`--output`は任意でもよいが、指定時は既存fileを上書きせずexclusive createする。成功時はstrict JSONをstdoutへも出す。pathそのものではなくinput SHA-256をprovenanceの中心にする。

実装は次を満たすこと。

1. `TrialRegistry.verify_all()`でregistry全体を認証する。
2. registryには2 trials以上必要。
3. return matrixのcandidate headerは、registry内の**全trial IDと集合として完全一致**しなければならない。欠落、余分、重複を拒否する。CSV列順は保持してよい。
4. 全trialの`dataset_ids`が完全一致しなければならない。
5. 全trialの`evaluation_protocol`が完全一致しなければならない。
6. CLI引数で統計設定を上書きさせない。共通`evaluation_protocol.phase3_evaluation`からだけ設定を読む。
7. `phase3_evaluation`のrequired schemaは次の通りとする。unknown/missing keyは拒否する。

```json
{
  "schema_version": "1",
  "scope": "development-oos",
  "partitions": 4,
  "bootstrap_samples": 10000,
  "mean_block_length": 10,
  "seed": 0,
  "initial_equity": "1000000",
  "distress_floor": "500000",
  "portfolio_weighting": "equal"
}
```

8. `bootstrap_samples`は10,000以上。`scope`は`development-oos`だけ。`portfolio_weighting`はこのversionでは`equal`だけを許可する。
9. `partitions`、`bootstrap_samples`、`seed`はboolを許さないinteger。equity/floorはcanonicalな有限decimal stringとしてparseする。`mean_block_length`も有限・正であること。
10. equal weightをCSV column orderに作り、`evaluate_return_matrix()`へ渡す。
11. 出力JSONには最低限、schema version、`declared_scope`、return matrix SHA-256/row count/start/end/candidate order、registry trial count/all trial IDs/strategy labels/common dataset IDs、`all_registry_trials_included: true`、使用したprotocol、統合diagnosticsを含める。
12. このcommandはaccept/reject判定を出さず、final holdoutを読まず、trial resultを自動確定しない。
13. registry全削除後にtrial/columnを減らす攻撃はlocal hashだけでは検出できないため、外部inventoryが必要という既存の制約を誇張しない。

### Step 3：CLI test

`tests/test_cli.py`または独立した新規test fileへ、最低限次を追加する。

- 2つ以上のtrialをregisterし、全trial IDをheaderに持つ同期return matrixを評価できる。
- 同一input/seedでbyte-equivalent JSONになる。
- output JSONが`allow_nan=False`でserialize可能。
- CSV列のtrial欠落、余分、未知IDを拒否。
- dataset IDs不一致を拒否。
- evaluation protocol不一致、unknown/missing keyを拒否。
- `scope=final-holdout`を拒否。
- `bootstrap_samples < 10000`を拒否。
- output既存fileを上書きしない。
- errorはtracebackではなくCLI終了code 1とstderrの`error:`へ正規化。

test dataは小さくしてよい。bootstrap pathは10,000を維持しても、row数を小さくすればworkは小さい。CSCV用に各halfのsample varianceが0にならない行列を使う。

### Step 4：文書とversion

実装・testが通った後だけ次を行う。

- `docs/PHASE3.md`へreturn matrix CSV contractと`evaluate-registry`例、全registry trials一致による保証範囲を追記。
- `README.md`のPhase 3節へcommandを短く追加。
- `docs/ROADMAP.md`のPhase 3 completion条件を実装実態に合わせる。利益が確認済みとは書かない。
- `docs/BROKER_CONSTRAINTS_2026-08-05.md`へのlinkをREADME/ROADMAPに残す。
- Phase 3 closeoutが完了した時だけ`pyproject.toml`と`src/fx_autotrade/__init__.py`を`0.3.0`へ揃える。backtest engine version `0.1.0`、data schema version、registry schema versionは意味が別なので安易に変更しない。
- test件数は最終実行結果の実数を書く。古い件数を推測で残さない。

### Step 5：最終検証と停止

bundled Python：

```powershell
& 'C:\Users\kojo_\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m unittest discover -s tests -t .
& 'C:\Users\kojo_\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m compileall -q src
```

さらにCLI smoke testを一度行い、temporary directoryだけへ成果物を作る。全test合格後、Phase 4へ進まず停止する。

報告には次だけを簡潔に含める。

- 完成した機能
- 変更file
- test総数・skip・失敗数
- 残る外部gate
- 設計上の未解決リスク

## 5. 変更時の安全規則

- editは`apply_patch`を使う。
- `git reset --hard`、`git checkout --`、既存file削除、recursive deleteをしない。
- userの既存変更を上書きしない。特に全fileがuntrackedである点に注意する。
- credential、account ID、token、passwordをrepository、log、test fixtureへ保存しない。
- OANDA/Rakutenへlogin、download、資金移動、注文送信をしない。
- dependencyを安易に追加しない。現在runtime dependencyはstandard libraryのみ。
- 最新broker条件を参照する必要が生じた場合は、公式一次資料だけを使う。
- 既存testの期待値を実装に合わせて弱めない。仕様変更が必要なら理由を報告して停止する。
- cosmetic refactorやPhase 4の先回りをしない。

## 6. 今回触らない外部gate

次はuserの操作・判断が必要であり、Terraが実行しない。

- OANDA東京MT5スタンダードsub-accountの確認
- OANDA公式MT5／MetaEditor 5のinstallとlogin
- 公式tick data downloadまたはterminalからの実履歴export
- credential入力
- demo/live口座への接続
- 資金移動、EA attach、自動売買許可、注文送信

broker方針は[ブローカー実装制約](BROKER_CONSTRAINTS_2026-08-05.md)に従う。主系はOANDA東京MT5スタンダード。OANDA MT4は2026-11-27終了予定のため新規対象外。楽天MT4は副系で、週次の手動再loginを運用上のcritical pathとする。

## 7. Phase 3完了後の次回候補

このrunでは実施しない。次回、別の明示promptで以下を扱う。

1. Phase 4の事前登録campaign設計。
2. H4～D1の低回転trendとbreakout strategyのcausal unit test。
3. 全candidateを同一data・cost・riskで走らせ、development OOS return matrixを生成するrunner。
4. OANDA実dataがない間は合成dataで配線だけ検証し、収益性を主張しない。

