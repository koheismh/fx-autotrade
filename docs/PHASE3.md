# Phase 3：統計検証基盤

更新日：2026-08-10

## 現在の状態

Phase 3は、**ローカル実装と合成データ・既知ケースによる自動テストまで完了**している。最終ホールドアウト、Walk-forward、PSR／DSR、CSCV-PBO、White Reality Check、同期ブロック・ブートストラップ、試行台帳に加え、これらを一つの同期収益行列へ適用する統合診断APIをPythonで利用できる。

これは、候補戦略に統計的優位性があることや、将来利益が得られることを意味しない。OANDA MT5の実データ取得とデータ版再現性確認はPhase 2の外部ゲートとして未完了であり、実データを使った戦略選抜もまだ実施していない。発注、口座接続、資金移動を行う機能は含まれない。

## 実装範囲

| 領域 | 実装 | 主な出力 |
|---|---|---|
| Sharpe統計 | 標本統計、PSR、期待最大Sharpe、DSR | 非年率Sharpe、歪度、Pearson kurtosis、確率 |
| 過剰最適化 | CSCVによるPBO | 全splitの選択戦略、OOS rank、logit、PBO |
| 時系列分割 | 最終ホールドアウト、rolling／anchored Walk-forward | development、purge、test、embargoの半開区間 |
| 多重検定 | centered stationary bootstrapによるWhite Reality Check | 最良戦略、観測統計量、補正p値 |
| ポートフォリオリスク | 同期stationary bootstrap | 最終資産・最大DDの分位点、破綻・非正資産確率 |
| 統合診断 | 候補収益行列を一度固定し、各統計を一括実行 | 候補別DSR、PBO、Reality Check、portfolio riskのJSON-safe tree |
| 試行台帳 | canonical JSONとSHA-256によるローカルtrial registry | trial ID、終端result ID、完全性検査 |
| return matrix | strictな同期CSVを同一読込みstreamのSHA-256へbinding | candidate列、UTC時刻、単純収益率、入力hash |
| CLI | `research register`、`record-result`、`verify-registry`、`split-plan`、`evaluate-registry` | 機械可読JSON、終了コード0／1 |

不正な非有限値、ゼロ分散、非矩形行列、組合せ爆発や過大なブートストラップ仕事量は、暗黙に補正せず例外として拒否する。上限はサービス運用の保証値ではなく、偶発的な資源枯渇を避けるための実装上の安全弁である。

## Sharpe統計の定義と前提

### 標本統計

このモジュールのSharpeはすべて**非年率**である。異なる頻度の値を比較する前に、同じ収益観測頻度へ揃える必要がある。

- Sharpeの分母は標本標準偏差（分母 `T - 1`）
- 歪度とkurtosisは、分母 `T` の2～4次中心モーメントから計算
- `pearson_kurtosis` は超過kurtosisではなく、正規分布が3となるPearson定義
- `sample_sharpe_statistics` は4件以上の有限かつ非定数な単純収益率を要求

### Probabilistic Sharpe Ratio

観測Sharpeを `SR_hat`、比較基準を `SR*`、観測数を `T`、歪度を `skew`、Pearson kurtosisを `kurtosis` とすると、実装するPSRは次のとおりである。

```text
PSR(SR*) = Phi(
    (SR_hat - SR*) * sqrt(T - 1)
    / sqrt(1 - skew * SR_hat + (kurtosis - 1) * SR_hat^2 / 4)
)
```

分母が正でない場合や、入力モーメントがPearsonのkurtosis-skewness不等式を満たさない場合は未定義として拒否する。

### Deflated Sharpe Ratio

DSRは、多数の候補を試すほど偶然に高いSharpeが得られる影響を、期待最大SharpeをPSRの比較基準にすることで補正する。独立な試行数を `N`、試行Sharpeの平均・分散を `mean_SR`、`V_SR`、Euler–Mascheroni定数を `gamma` とすると、実装する近似は次のとおりである。

```text
E[max(SR)] ~= mean_SR + sqrt(V_SR) * (
    (1 - gamma) * Phi^-1(1 - 1/N)
    + gamma * Phi^-1(1 - 1/(N*e))
)

DSR = PSR(E[max(SR)])
```

既定の帰無平均 `mean_SR` は0である。統合APIでは候補列のSharpe分散を分母 `N` の母分散として計算し、候補Sharpeの実測平均も参考値として出力するが、DSRの帰無平均には加えず0を渡す。`N` は入力した全候補列を独立試行として扱う。都合のよい候補だけを入力してはならず、同じ研究系列で実際に試す候補集合を事前登録する。試行間に強い依存がある場合、単純な候補数を独立試行数とする近似は楽観的になり得るため、候補列の定義と依存の扱いを評価protocolへ事前登録する。

## CSCV-PBO

`cscv_pbo` は、行が同期観測、列が候補戦略である `T x N` の収益行列を受け取る。

1. 行を、同じ長さの連続した偶数個 `S` のblockへ分割する。
2. `C(S, S/2)` 通りの全組合せについて、半分をin-sample、補集合をout-of-sampleにする。
3. 各半分で非年率Sharpeを計算し、ISで最良の列を選ぶ。
4. その列のOOS昇順midrankを `N + 1` で割り、`lambda = log(r / (1 - r))` とする。
5. `lambda <= 0` となるsplitの比率をPBOとする。

IS同率時は列indexが小さい戦略を選び、OOS同率時はmidrankを使う。行数は `S` で割り切れ、各IS／OOS半分に2観測以上が必要である。どこかのsplitでSharpeがゼロ分散になる場合は、PBOを便宜的に決めず拒否する。

この実装はBaileyらのCSCV枠組みを固定した決定的な実装であり、実行可能性を保つため `S <= 22`、最大100万split、さらに行列と総仕事量の上限を設けている。PBOだけで戦略を採用せず、DSR、Walk-forward、コストstress、集中度、DD分布と併用する。

## 未見データとWalk-forward

### 最終ホールドアウト

`final_holdout_split` は末尾の既定20%を切り上げで封印する。ホールドアウト直前に `holdout-purge-size` を確保し、ラベル生成期間がdevelopmentから最終ホールドアウトへ跨ぐことを防ぐ。返される範囲は `development -> purged -> holdout` の連続した半開区間 `[start, stop)` である。

これはアクセス権限を強制する保管庫ではなく、**手続き上の境界**である。データファイルを直接読める利用者が最終ホールドアウトを見ることまでは防げない。Phase 4では分割計画とdataset IDを事前登録し、採用判断が固まるまでホールドアウト結果を生成しない。

### Walk-forward

`walk_forward_splits` は位置indexに基づき、各foldを次の順で作る。

```text
train -> purged -> test -> embargoed
```

rollingでは学習幅を固定し、`--anchored` ではindex 0から学習区間を拡張する。既定の次fold開始幅は `test_size + embargo_size` であり、明示する `step_size` もこれ以上を要求するため、OOS区間の重複やembargoの迂回を許さない。年月の長さそのものは解釈しないため、「3年学習、6か月評価」などは対象timeframeからbar数へ変換し、変換規則を事前登録する。

## 同期stationary bootstrap

Politis–Romano型stationary bootstrapでは、平均block長を `L` とし、各位置で確率 `1/L` で一様な行からblockを再開する。それ以外は直前indexの次の行へ進み、末尾では循環する。seedを固定すると同じindex経路を再現できる。

行が時刻、列が通貨・戦略である場合、**一つのindex経路を行全体へ同時に適用する**。列ごとに別々のindexを引かないため、同時刻の横断相関を保持する。

### White Reality Check

入力は、各候補戦略のbenchmarkに対する純performance differentialである。観測統計量は `max_j sqrt(T) * mean_j`。各列を観測平均でcenterして同期stationary bootstrapを行い、p値は有限回標本で0を返さない保守的な補正 `(exceedances + 1) / (B + 1)` を使う。既定は10,000 bootstrap標本である。

### ポートフォリオリスク

入力は単純収益率の同期行列と固定weightである。各行のweighted sumをポートフォリオ収益率とし、既定10,000経路を生成する。各経路について次を返す。

- 最終資産と最大DDの `p01`、`p05`、`p50`、`p95`、`p99`
- 最悪の最終資産と最大DD
- distress floor到達確率と資産非正確率

distress floorへ初めて到達した経路は、その時点で取引停止して資産を固定するfail-closed規則である。ブートストラップは観測履歴が将来regimeの代理になるという仮定を置く。履歴にない急変、流動性消失、相関構造の崩壊を自動生成するものではないため、別途stress scenarioが必要である。

## 統合診断API

`evaluate_return_matrix` は、候補名、同期収益行列、CSCV partition数、固定weight、初期資産、distress floor、bootstrap設定を一度受け取り、次をまとめて計算する。

- 各候補の標本Sharpe統計とDSR
- 全候補のCSCV-PBO
- ゼロ収益differentialをbenchmarkとするWhite Reality Check
- 同じ候補列とweightによるportfolio bootstrap risk

候補名とweightは列順へ厳密にbindingされる。候補Sharpeの母分散、DSRの帰無平均0、非年率、zero benchmark、seed、bootstrap標本数を結果へ明記し、`allow_nan=False` でJSON化できる決定的なtreeを返す。

このAPIは診断専用であり、採否を自動決定せず、最終ホールドアウトを開いたり読み込んだりしない。また、候補列を独立試行として数えるため、同一戦略の近接parameterを多数並べた場合の有効試行数を自動推定しない。候補familyの境界と採否条件は呼出し前に事前登録する。

## Return matrixとregistry連動評価

`research evaluate-registry`用の収益CSVは、quoteや埋込改行を許さないstrictな物理行形式である。

```csv
timestamp,<trial-id-1>,<trial-id-2>,...
2026-01-01T00:00:00Z,0.001,-0.002,...
```

- headerは`timestamp`から始め、以降は2件以上の一意な64桁trial IDとする。
- 時刻はcanonical UTC `Z`、strictly increasingである。
- 各値は指数表記、空白、`NaN`、`Infinity`を含まない有限のplain decimal単純収益率とする。
- UTF-8 BOM、quote、blank row、bare CR、列過不足を拒否する。
- readerは64 MiB file、1 MiB physical line、500,000 row、10,000 candidate列、5,000,000 cellの上限をstreaming中に検査し、解析した同じbyte列のSHA-256を返す。

`evaluate-registry`はまずregistry全体を認証する。CSVのcandidate header集合はそのregistryの**全trial ID集合と完全一致**しなければならない。さらに全trialの`dataset_ids`と`evaluation_protocol`が完全一致しなければ失敗する。このため、専用registryを一研究familyへ割り当てれば、通常の操作で都合のよいtrial列だけを統計診断へ渡すことを防げる。ただしregistry全体を削除して作り直す行為はlocal hashだけでは検出できず、外部inventory／backupが依然として必要である。

統計設定はCLI optionで与えず、全trialで共通の`evaluation_protocol.phase3_evaluation`へ事前登録する。schema v1は次のkeyだけを許可する。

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

このversionは`development-oos`とequal weightだけを受け付ける。最終holdoutを示すscope、10,000未満のbootstrap、unknown/missing key、既存出力fileの上書きを拒否する。成功JSONはinput hash、時刻範囲、trial列順、全trial ID、strategy label、共通dataset ID、protocol、診断結果を含むが、採否判定・holdout読込み・terminal result記録は行わない。

## Trial registry

### 記録ライフサイクル

trial definitionには次の6項目を正確に含める。

- `hypothesis`
- `strategy`
- 1件以上の64桁小文字SHA-256 `dataset_ids`
- `parameters`
- `evaluation_protocol`
- canonical UTCの `created_at`

JSONをkey順・空白なしのcanonical UTF-8へ変換し、`trial_id`を除いたdefinitionのSHA-256をtrial IDにする。同一定義の再登録は何も変更しないidempotent操作である。結果は `completed` または `failed` の終端状態として、trialごとに一度だけ記録できる。同じ内容でも2回目の結果記録は拒否する。不合格や品質gate失敗も `failed` として残す。

`verify-registry` はcanonical encoding、self-hash、ファイル名とIDのbinding、孤立result、不正なfilenameを検査する。各JSON recordは4 MiB以下、nestingは64以下に制限される。

### 保証しないこと

このregistryは**ローカルの単一writer用evidence store**であり、transactional databaseやWORM保管ではない。

- 同時multi-writerを調停しない
- SHA-256は電子署名ではない
- 書換権限を持つ攻撃者による、内容の再hashを伴う置換を防がない
- registry全体の削除を、正当に空のregistryと区別できない
- process／OS障害後に無害なstaging fileが残る場合がある

試行の削除や選択的な非開示まで検出するには、外部の署名付きinventory、独立backup、またはappend-only／WORM保管が必要である。現実の採用判断前に、registry snapshotをリポジトリ外へ定期保存する運用を別途確定する。

## CLI使用例

### 1. 分割計画を固定する

```powershell
.venv\Scripts\fx-autotrade research split-plan `
  --samples 100000 `
  --holdout-fraction 0.20 `
  --holdout-purge-size 240 `
  --train-size 30000 `
  --test-size 5000 `
  --purge-size 240 `
  --embargo-size 120 `
  --anchored
```

出力は `development`、`holdout_purged`、`final_holdout` と全foldのindex範囲を含むJSONである。Phase 4ではこの出力値をtrialの `evaluation_protocol` に入れる。

### 2. 試行を事前登録する

`trial-definition.json` の例。`dataset_ids` は実際に取り込んだmanifestのdataset IDへ置き換える。

```json
{
  "hypothesis": "Breakout expectancy remains positive after registered cost stress.",
  "strategy": "breakout-v1",
  "dataset_ids": [
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  ],
  "parameters": {
    "lookback": 20,
    "risk_fraction": 0.005
  },
  "evaluation_protocol": {
    "holdout_fraction": "0.20",
    "split_plan": "artifacts/split-plan-v1.json",
    "trial_count_policy": "all preregistered variants in this research family",
    "phase3_evaluation": {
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
  },
  "created_at": "2026-08-05T00:00:00Z"
}
```

```powershell
.venv\Scripts\fx-autotrade research register `
  --registry artifacts/trial-registry `
  --definition trial-definition.json
```

成功時は64桁の `trial_id` を含むJSONを標準出力へ返す。時刻は `Z` で終わるcanonical UTCだけを受け付け、JSONの重複keyや `NaN`／`Infinity` は拒否する。

### 3. 終端結果を記録する

`trial-result.json` は任意のJSON objectでよいが、採否だけでなく、使用したseed、試行数、DSR、PBO、Reality Check p値、DD分位点、全gate結果を保存する。

```powershell
.venv\Scripts\fx-autotrade research record-result `
  --registry artifacts/trial-registry `
  --trial-id <registerで返されたtrial_id> `
  --status completed `
  --result trial-result.json `
  --recorded-at 2026-08-06T00:00:00Z
```

計算や品質gateが途中で失敗した場合は、原因をJSONへ入れて `--status failed` として記録する。

### 4. registry全体を検査する

```powershell
.venv\Scripts\fx-autotrade research verify-registry `
  --registry artifacts/trial-registry
```

### 5. registryに束縛したdevelopment OOSを評価する

各trialの`evaluation_protocol`を上記schemaへ合わせ、CSV列名へ`register`で得た全trial IDを設定する。

```powershell
.venv\Scripts\fx-autotrade research evaluate-registry `
  --registry artifacts/trial-registry-family-001 `
  --returns artifacts/research/development-oos-returns.csv `
  --output artifacts/research/evaluation.json
```

`--output`は任意である。指定時は新規fileだけをexclusive createし、既存の証拠JSONを置換しない。標準出力とoutput fileは同じcanonical JSON byte列である。

```python
from fx_autotrade.statistics import (
    cscv_pbo,
    deflated_sharpe_ratio,
    sample_sharpe_statistics,
)
from fx_autotrade.evaluation import evaluate_return_matrix
from fx_autotrade.validation import (
    bootstrap_portfolio_risk,
    white_reality_check,
)
```

## 自動テストで確認した範囲

最終検証（2026-08-10）ではfull suite **210 tests成功、1 skipped、0 failures** だった。skipはlocalにOANDA MT5／MetaEditor 5がない外部環境testである。Phase 3固有の既知ケースには次を含む。

- Normal CDF／inverse CDF、PSR、期待最大Sharpe、DSRの既知値
- CSCV-PBOが安定順位で0、IS勝者反転で1、同率logit 0でoverfit側となること
- 最終20%の切上げ、ホールドアウト前purge、rolling／anchored foldの境界
- seed固定bootstrapの再現性と、列間同期の保持
- White Reality Checkの明確な正differentialと保守的な帰無ケース
- distress到達後の停止、最終資産・最大DD分布
- 統合診断と下位APIの一致、母分散 `N`、帰無平均0、決定的なJSON-safe出力
- trial／resultのno-overwrite、改変・孤立result・重複JSON keyの検出
- `research` CLIによる登録、終端結果、全件検査、分割計画の一連動作
- return matrixのstrict形式、resource上限、hash binding、registry全trial照合、protocol拒否、no-overwrite出力

合格したのは合成・決定的ケースに対するローカル実装である。実OANDAデータ、未知regime、実コスト、strategy family全体を使った統計的検出力と校正は未検証である。

## 原資料

- David H. Bailey and Marcos López de Prado, [The Deflated Sharpe Ratio: Correcting for Selection Bias, Backtest Overfitting, and Non-Normality](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)
- David H. Bailey, Jonathan Borwein, Marcos López de Prado, and Qiji Jim Zhu, [The Probability of Backtest Overfitting](https://escholarship.org/content/qt4w1110bb/qt4w1110bb.pdf)
- Halbert White, [A Reality Check for Data Snooping](https://doi.org/10.1111/1468-0262.00152)
- Dimitris N. Politis and Joseph P. Romano, [The Stationary Bootstrap](https://doi.org/10.1080/01621459.1994.10476870)

## 次の外部ゲート

1. OANDA MT5／MetaEditor 5を公式経路で導入する。
2. exporterを実サーバーの短期履歴でコンパイル・実行する。
3. Phase 2の品質gateと再取得時のデータ版再現性を確認する。
4. dataset ID、分割計画、全trial family、seed、採否条件を事前登録する。
5. developmentだけでPhase 4の比較を行い、最終ホールドアウトは採用候補固定後に一度だけ評価する。

認証情報の入力、外部口座への接続、発注、資金移動は自動実行しない。
